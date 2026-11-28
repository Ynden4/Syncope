"""Guarded writer sequencing and local atomic replacement tests."""

from __future__ import annotations

import asyncio
import hashlib
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

import factories.playlist_sync as harness
from factories.devices import make_root, make_windows_device
from factories.playlist_plans import CREATED, fact, make_pair, make_plan, make_write
from syncope.application.playlists.sync.models import (
    AudioGuard,
    PlaylistPlanStaleError,
    PlaylistPublishRejected,
    PlaylistReplaceRequest,
    PlaylistSyncObservation,
    PlaylistSyncStepState,
)
from syncope.application.playlists.sync.reads import PlaylistSyncReads
from syncope.application.playlists.sync.writer import PlaylistSyncWriter
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.sync.models import FileEvidence
from syncope.domain.tracks.models import TrackId
from syncope.infra.fs.windows.playlist_publish import WindowsPlaylistPublisher


class FakePublisher:
    def __init__(
        self,
        *,
        supported: bool = True,
        data: bytes | None = None,
        corrupt: bool = False,
        reads: FakeReads | None = None,
        unsupported_paths: set[str] | None = None,
        cancel: bool = False,
    ) -> None:
        self.supported = supported
        self.data = data
        self.corrupt = corrupt
        self.reads = reads
        self.unsupported_paths = unsupported_paths or set()
        self.cancel = cancel
        self.requests: list[PlaylistReplaceRequest] = []

    async def supports(self, location: DeviceLocation) -> bool:
        return self.supported and location.raw_path not in self.unsupported_paths

    async def read(self, location, expected: FilePrecondition, *, max_bytes: int) -> bytes:
        del location, expected, max_bytes
        return b"" if self.data is None else self.data

    async def replace(self, request: PlaylistReplaceRequest) -> None:
        if self.cancel:
            raise asyncio.CancelledError
        self.requests.append(request)
        self.data = b"other" if self.corrupt else request.output
        if self.reads is not None:
            self.reads.current = self.data
            self.reads.files[request.location.raw_path] = self.data


class FakeReads:
    def __init__(self, *, guard_ok: bool = True, playlist_ok: bool = True, post_size: int = 0) -> None:
        self.guard_ok = guard_ok
        self.playlist_ok = playlist_ok
        self.post_size = post_size
        self.stale_paths: set[str] = set()
        self.guard_checks = 0
        self.current = b"audio"
        self.files: dict[str, bytes] = {}

    async def read_playlist_bytes(self, entry, transport, location, expected, *, max_bytes: int) -> bytes:
        del entry, transport, expected, max_bytes
        return self.files.get(location.raw_path, self.current)

    async def verify_audio_guard(self, *args: object, **kwargs: object) -> bool:
        self.guard_checks += 1
        return self.guard_ok

    async def verify_playlist_fact(self, fact, *args: object, **kwargs: object) -> bool:
        return self.playlist_ok and fact.location.raw_path not in self.stale_paths

    async def observe_file(self, device, transport, location) -> FileEvidence:
        del device, transport
        size = len(self.files[location.raw_path]) if location.raw_path in self.files else self.post_size
        return FileEvidence(
            location=location,
            size=size,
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
    pc = harness.make_entry("pc")
    phone = harness.make_entry("phone")
    return {
        DeviceId("pc"): (pc, harness.FakeTransport(pc.device, {})),
        DeviceId("phone"): (phone, harness.FakeTransport(phone.device, {})),
    }


def test_writer_preflights_guards_then_replaces_and_postchecks() -> None:
    plan = plan_with_write()
    output = plan.writes[0].output_utf8.encode("utf-8")
    reads = FakeReads(post_size=len(output))
    publisher = FakePublisher(data=b"audio", reads=reads)
    writer = PlaylistSyncWriter(cast(PlaylistSyncReads, reads), lambda device, transport: publisher)
    outcomes = asyncio.run(writer.apply(plan, devices()))
    assert outcomes == (type(outcomes[0])(0, PlaylistSyncStepState.DONE, None, PlaylistSyncObservation.PUBLISHED),)
    assert reads.guard_checks == 2
    request = publisher.requests[0]
    assert request.output == output
    assert request.output_sha256 == hashlib.sha256(output).hexdigest()
    assert request.original_sha256 == plan.writes[0].target.sha256


def test_writer_blocks_all_writes_when_a_guard_is_stale() -> None:
    plan = plan_with_write()
    publisher = FakePublisher()
    writer = PlaylistSyncWriter(cast(PlaylistSyncReads, FakeReads(guard_ok=False)), lambda device, transport: publisher)
    outcomes = asyncio.run(writer.apply(plan, devices()))
    assert outcomes[0].state is PlaylistSyncStepState.FAILED
    assert outcomes[0].code == "playlist_plan_stale"
    assert publisher.requests == []


def test_writer_blocks_all_writes_when_the_playlist_fact_is_stale() -> None:
    plan = plan_with_write()
    publisher = FakePublisher()
    writer = PlaylistSyncWriter(
        cast(PlaylistSyncReads, FakeReads(playlist_ok=False)), lambda device, transport: publisher
    )
    outcomes = asyncio.run(writer.apply(plan, devices()))
    assert outcomes[0].code == "playlist_plan_stale"
    assert publisher.requests == []


def test_writer_blocks_only_the_unsupported_pair_and_leaves_it_pending() -> None:
    left_a = fact("pc", r"C:\Music\Lists\A.m3u8")
    right_a = fact("phone", "/storage/emulated/0/Music/Lists/A.m3u8")
    left_b = fact("pc", r"C:\Music\Lists\B.m3u8")
    right_b = fact("phone", "/storage/emulated/0/Music/Lists/B.m3u8")
    pair_a = make_pair(pair_id="pair-a", mode="master", leader_device_id=DeviceId("pc"), left=left_a, right=right_a)
    pair_b = make_pair(pair_id="pair-b", mode="master", leader_device_id=DeviceId("pc"), left=left_b, right=right_b)
    write_a = make_write(pair_id="pair-a", target=left_a)
    write_b = make_write(pair_id="pair-b", target=left_b)
    plan = make_plan(pairs=(pair_a, pair_b), writes=(write_a, write_b))
    reads = FakeReads(post_size=len(write_a.output_utf8.encode("utf-8")))
    publisher = FakePublisher(reads=reads, unsupported_paths={write_b.target.location.raw_path})
    writer = PlaylistSyncWriter(cast(PlaylistSyncReads, reads), lambda device, transport: publisher)

    outcomes = asyncio.run(writer.apply(plan, devices()))

    assert outcomes[0].state is PlaylistSyncStepState.DONE
    assert outcomes[1].state is PlaylistSyncStepState.PENDING
    assert outcomes[1].code == "replace_unavailable"
    assert [request.location.raw_path for request in publisher.requests] == [write_a.target.location.raw_path]


def test_writer_rechecks_the_untouched_source_before_first_publish() -> None:
    plan = plan_with_write()
    reads = FakeReads()
    reads.stale_paths.add(plan.pairs[0].right.location.raw_path)
    publisher = FakePublisher()
    writer = PlaylistSyncWriter(cast(PlaylistSyncReads, reads), lambda device, transport: publisher)

    outcomes = asyncio.run(writer.apply(plan, devices()))

    assert outcomes[0].state is PlaylistSyncStepState.FAILED
    assert outcomes[0].code == "playlist_plan_stale"
    assert publisher.requests == []


def test_writer_marks_cancellation_after_backup_uncertain_before_reraising() -> None:
    plan = plan_with_write()
    reads = FakeReads()
    publisher = FakePublisher(cancel=True)
    writer = PlaylistSyncWriter(cast(PlaylistSyncReads, reads), lambda device, transport: publisher)
    finished = []

    async def on_finish(index, outcome) -> None:
        finished.append((index, outcome))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(writer.apply(plan, devices(), on_finish=on_finish))
    assert finished[0][1].state is PlaylistSyncStepState.UNCERTAIN
    assert finished[0][1].code == "playlist_publish_uncertain"


def test_writer_verifies_the_first_peer_write_before_the_second() -> None:
    left = fact("pc", r"C:\Music\Lists\Peer.m3u8")
    right = fact("phone", "/storage/emulated/0/Music/Lists/Peer.m3u8")
    pair = make_pair(pair_id="pair-1", mode="bidirectional", left=left, right=right)
    write_left = make_write(pair_id="pair-1", target=left, output="#EXTM3U\nleft\n")
    write_right = make_write(pair_id="pair-1", target=right, output="#EXTM3U\nright\n")
    plan = make_plan(pairs=(pair,), writes=(write_left, write_right))
    reads = FakeReads()
    reads.files[left.location.raw_path] = b"audio"
    reads.files[right.location.raw_path] = b"audio"
    publisher = FakePublisher(reads=reads)
    writer = PlaylistSyncWriter(cast(PlaylistSyncReads, reads), lambda device, transport: publisher)

    outcomes = asyncio.run(writer.apply(plan, devices()))

    assert [outcome.state for outcome in outcomes] == [
        PlaylistSyncStepState.DONE,
        PlaylistSyncStepState.DONE,
    ]
    assert reads.files[left.location.raw_path] == write_left.output_utf8.encode("utf-8")
    assert reads.files[right.location.raw_path] == write_right.output_utf8.encode("utf-8")


def test_writer_conflicts_with_external_change_after_first_peer_write() -> None:
    left = fact("pc", r"C:\Music\Lists\Peer.m3u8")
    right = fact("phone", "/storage/emulated/0/Music/Lists/Peer.m3u8")
    pair = make_pair(pair_id="pair-1", mode="bidirectional", left=left, right=right)
    write_left = make_write(pair_id="pair-1", target=left, output="#EXTM3U\nleft\n")
    write_right = make_write(pair_id="pair-1", target=right, output="#EXTM3U\nright\n")
    plan = make_plan(pairs=(pair,), writes=(write_left, write_right))
    reads = FakeReads()
    reads.files[left.location.raw_path] = b"audio"
    reads.files[right.location.raw_path] = b"audio"
    publisher = FakePublisher(reads=reads)
    writer = PlaylistSyncWriter(cast(PlaylistSyncReads, reads), lambda device, transport: publisher)

    async def on_finish(index, outcome) -> None:
        del outcome
        if index == 0:
            reads.files[left.location.raw_path] = b"external"

    with pytest.raises(PlaylistPlanStaleError, match="changed after its first planned write"):
        asyncio.run(writer.apply(plan, devices(), on_finish=on_finish))
    assert reads.files[right.location.raw_path] == b"audio"


def test_writer_fails_when_audio_reference_changes_after_publication() -> None:
    plan = plan_with_write()

    class FlippingReads(FakeReads):
        async def verify_audio_guard(self, *args: object, **kwargs: object) -> bool:
            del args, kwargs
            self.guard_checks += 1
            return self.guard_checks == 1

    reads = FlippingReads()
    publisher = FakePublisher(reads=reads)
    writer = PlaylistSyncWriter(cast(PlaylistSyncReads, reads), lambda device, transport: publisher)
    with pytest.raises(PlaylistPlanStaleError, match="audio postcheck"):
        asyncio.run(writer.apply(plan, devices()))


def test_writer_reports_unavailable_and_postcheck_failures() -> None:
    plan = plan_with_write()
    writer = PlaylistSyncWriter(
        cast(PlaylistSyncReads, FakeReads(post_size=0)), lambda device, transport: FakePublisher(supported=False)
    )
    outcomes = asyncio.run(writer.apply(plan, devices()))
    assert outcomes[0].code == "replace_unavailable"

    output = plan.writes[0].output_utf8.encode("utf-8")
    reads = FakeReads(post_size=len(output))
    writer = PlaylistSyncWriter(
        cast(PlaylistSyncReads, reads),
        lambda device, transport: FakePublisher(data=b"audio", corrupt=True, reads=reads),
    )
    outcomes = asyncio.run(writer.apply(plan, devices()))
    assert outcomes[0].code == "playlist_postcheck_failed"
    assert outcomes[0].observation is PlaylistSyncObservation.DIVERGENT


@pytest.mark.skipif(sys.platform != "win32", reason="Windows checked-handle publisher")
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
