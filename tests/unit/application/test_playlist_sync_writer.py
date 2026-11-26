"""Guarded writer sequencing and local atomic replacement tests."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

import factories.playlist_sync as harness
from factories.devices import make_root, make_windows_device
from syncope.application.playlists.sync_models import (
    AudioGuard,
    PlaylistPublishRejected,
    PlaylistReplaceRequest,
    PlaylistSyncObservation,
    PlaylistSyncStepState,
)
from syncope.application.playlists.sync_reads import PlaylistSyncReads
from syncope.application.playlists.sync_writer import PlaylistSyncWriter
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.sync.models import FileEvidence
from syncope.domain.tracks.models import TrackId
from syncope.infra.fs.windows.playlist_publish import WindowsPlaylistPublisher
from unit.application.test_playlist_merge import CREATED, fact, make_pair, make_plan, make_write


class FakePublisher:
    def __init__(
        self,
        *,
        supported: bool = True,
        data: bytes | None = None,
        corrupt: bool = False,
        reads: FakeReads | None = None,
    ) -> None:
        self.supported = supported
        self.data = data
        self.corrupt = corrupt
        self.reads = reads
        self.requests: list[PlaylistReplaceRequest] = []

    async def supports(self, location: DeviceLocation) -> bool:
        return self.supported

    async def read(self, location, expected: FilePrecondition, *, max_bytes: int) -> bytes:
        del location, expected, max_bytes
        return b"" if self.data is None else self.data

    async def replace(self, request: PlaylistReplaceRequest) -> None:
        self.requests.append(request)
        self.data = b"other" if self.corrupt else request.output
        if self.reads is not None:
            self.reads.current = self.data


class FakeReads:
    def __init__(self, *, guard_ok: bool = True, playlist_ok: bool = True, post_size: int = 0) -> None:
        self.guard_ok = guard_ok
        self.playlist_ok = playlist_ok
        self.post_size = post_size
        self.guard_checks = 0
        self.current = b"audio"

    async def read_playlist_bytes(self, entry, transport, location, expected, *, max_bytes: int) -> bytes:
        del entry, transport, location, expected, max_bytes
        return self.current

    async def verify_audio_guard(self, *args: object, **kwargs: object) -> bool:
        self.guard_checks += 1
        return self.guard_ok

    async def verify_playlist_fact(self, *args: object, **kwargs: object) -> bool:
        return self.playlist_ok

    async def observe_file(self, device, transport, location) -> FileEvidence:
        return FileEvidence(
            location=location,
            size=self.post_size,
            modified_at=CREATED,
            sha256=None,
        )


def plan_with_write(output: str = "#EXTM3U\nC:\\Music\\A.flac\n"):
    pair = make_pair(
        mode="master",
        leader_device_id=DeviceId("pc"),
        audio_guards=(AudioGuard(fact=fact("pc", r"C:\Music\A.flac"), track_id=TrackId("track-a")),),
    )
    write = make_write(pair_id="pair-1", target=pair.left, output=output)
    return make_plan(pairs=(pair,), writes=(write,))


def devices():
    entry = harness.make_entry("pc")
    transport = harness.FakeTransport(entry.device, {})
    return {DeviceId("pc"): (entry, transport)}


def test_writer_preflights_guards_then_replaces_and_postchecks() -> None:
    plan = plan_with_write()
    output = plan.writes[0].output_utf8.encode("utf-8")
    reads = FakeReads(post_size=len(output))
    publisher = FakePublisher(data=b"audio", reads=reads)
    writer = PlaylistSyncWriter(cast(PlaylistSyncReads, reads), lambda device: publisher)
    outcomes = asyncio.run(writer.apply(plan, devices()))
    assert outcomes == (type(outcomes[0])(0, PlaylistSyncStepState.DONE, None, PlaylistSyncObservation.PUBLISHED),)
    assert reads.guard_checks == 1
    request = publisher.requests[0]
    assert request.output == output
    assert request.output_sha256 == hashlib.sha256(output).hexdigest()
    assert request.original_sha256 == plan.writes[0].target.sha256


def test_writer_blocks_all_writes_when_a_guard_is_stale() -> None:
    plan = plan_with_write()
    publisher = FakePublisher()
    writer = PlaylistSyncWriter(cast(PlaylistSyncReads, FakeReads(guard_ok=False)), lambda device: publisher)
    outcomes = asyncio.run(writer.apply(plan, devices()))
    assert outcomes[0].state is PlaylistSyncStepState.FAILED
    assert outcomes[0].code == "playlist_plan_stale"
    assert publisher.requests == []


def test_writer_blocks_all_writes_when_the_playlist_fact_is_stale() -> None:
    plan = plan_with_write()
    publisher = FakePublisher()
    writer = PlaylistSyncWriter(cast(PlaylistSyncReads, FakeReads(playlist_ok=False)), lambda device: publisher)
    outcomes = asyncio.run(writer.apply(plan, devices()))
    assert outcomes[0].code == "playlist_plan_stale"
    assert publisher.requests == []


def test_writer_reports_unavailable_and_postcheck_failures() -> None:
    plan = plan_with_write()
    writer = PlaylistSyncWriter(
        cast(PlaylistSyncReads, FakeReads(post_size=0)), lambda device: FakePublisher(supported=False)
    )
    outcomes = asyncio.run(writer.apply(plan, devices()))
    assert outcomes[0].code == "replace_unavailable"

    output = plan.writes[0].output_utf8.encode("utf-8")
    reads = FakeReads(post_size=len(output))
    writer = PlaylistSyncWriter(
        cast(PlaylistSyncReads, reads),
        lambda device: FakePublisher(data=b"audio", corrupt=True, reads=reads),
    )
    outcomes = asyncio.run(writer.apply(plan, devices()))
    assert outcomes[0].code == "playlist_postcheck_failed"
    assert outcomes[0].observation is PlaylistSyncObservation.DIVERGENT


def test_local_publisher_replaces_atomically_and_rejects_stale_bytes(tmp_path: Path) -> None:
    device = make_windows_device(roots=(make_root(str(tmp_path), "music"),))
    target = tmp_path / "Mix.m3u8"
    target.write_bytes(b"#EXTM3U\nold\n")
    info = target.stat()
    expected = FilePrecondition(
        size=info.st_size,
        modified_at=datetime.fromtimestamp(info.st_mtime, UTC),
    )
    evidence = FileEvidence(
        location=DeviceLocation(DeviceId("pc"), str(target)),
        size=info.st_size,
        modified_at=expected.modified_at,
        sha256=hashlib.sha256(target.read_bytes()).hexdigest(),
    )
    publisher = WindowsPlaylistPublisher(device)
    location = evidence.location
    assert asyncio.run(publisher.supports(location))
    output = b"#EXTM3U\nnew\n"
    request = PlaylistReplaceRequest(
        location=location,
        expected=expected,
        original_sha256=evidence.sha256 or "",
        output=output,
        output_sha256=hashlib.sha256(output).hexdigest(),
    )
    asyncio.run(publisher.replace(request))
    assert target.read_bytes() == output
    assert not [path for path in tmp_path.iterdir() if path.name.startswith(".syncope-playlist-")]

    stale = PlaylistReplaceRequest(
        location=location,
        expected=expected,
        original_sha256=evidence.sha256 or "",
        output=b"#EXTM3U\nagain\n",
        output_sha256=hashlib.sha256(b"#EXTM3U\nagain\n").hexdigest(),
    )
    with pytest.raises(PlaylistPublishRejected):
        asyncio.run(publisher.replace(stale))
    assert target.read_bytes() == output
