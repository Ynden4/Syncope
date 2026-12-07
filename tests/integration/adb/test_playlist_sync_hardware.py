"""Opt-in guarded playlist replacement against a disposable real Android root."""

from __future__ import annotations

import asyncio
import hashlib
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from syncope.application.playlists.sync.models import PlaylistReplaceRequest
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.errors import PlaylistPublishRejected
from syncope.infra.adb._shell import quote
from syncope.infra.adb.android_device import AndroidDevice

pytestmark = [
    pytest.mark.hardware,
    pytest.mark.skipif(
        not os.environ.get("SYNCOPE_ANDROID_SERIAL") or not os.environ.get("SYNCOPE_ANDROID_ROOT"),
        reason="set SYNCOPE_ANDROID_SERIAL and SYNCOPE_ANDROID_ROOT to run hardware checks",
    ),
]


def make_adapter() -> AndroidDevice:
    root = DeviceRoot(raw=os.environ["SYNCOPE_ANDROID_ROOT"], slot="hardware")
    device = Device(
        device_id=DeviceId("hardware"),
        kind=DeviceKind.ANDROID,
        roots=(root,),
        target_root=root,
    )
    return AndroidDevice(device, serial=os.environ["SYNCOPE_ANDROID_SERIAL"])


def test_guarded_replace_or_honest_refusal_preserves_playlist(tmp_path: Path) -> None:
    adapter = make_adapter()
    root = os.environ["SYNCOPE_ANDROID_ROOT"].rstrip("/")
    token = uuid.uuid4().hex
    remote_dir = f"{root}/.syncope-playlist-{token}"
    remote_playlist = f"{remote_dir}/Mix.m3u8"
    remote_audio = f"{remote_dir}/A.flac"
    location = DeviceLocation(DeviceId("hardware"), remote_playlist)
    audio_location = DeviceLocation(DeviceId("hardware"), remote_audio)
    original = b"#EXTM3U\nA.flac\n"
    output = b"#EXTM3U\nA.flac\nB.flac\n"
    source = tmp_path / "Mix.m3u8"
    source.write_bytes(original)
    audio = tmp_path / "A.flac"
    audio.write_bytes(b"audio-bytes")
    audio_sha256 = hashlib.sha256(audio.read_bytes()).hexdigest()
    stamp = int(datetime(2025, 1, 2, tzinfo=UTC).timestamp())
    os.utime(source, (stamp, stamp))
    os.utime(audio, (stamp, stamp))

    async def scenario() -> None:
        publisher = adapter.playlist_publisher()
        try:
            await adapter.push(source, location, expected=_precondition(source))
            await adapter.push(audio, audio_location, expected=_precondition(audio))
            snapshot = await adapter.take_snapshot_for([location, audio_location])
            playlist_entry = next(
                entry for entry in snapshot.snapshot.entries if entry.location.raw_path == remote_playlist
            )
            request = PlaylistReplaceRequest(
                location=location,
                expected=_precondition_value(playlist_entry.size, playlist_entry.modified_at),
                original_sha256=hashlib.sha256(original).hexdigest(),
                output=output,
                output_sha256=hashlib.sha256(output).hexdigest(),
            )
            supported = await publisher.supports(location)
            if supported:
                await publisher.replace(request)
                published = await adapter.read_slice(location, 0, len(output))
                assert published == output
                assert published.startswith(b"#EXTM3U\n")
                assert published.count(b"\n") >= 2
            else:
                with pytest.raises(PlaylistPublishRejected):
                    await publisher.replace(request)
                current = await adapter.read_slice(location, 0, len(original))
                assert current == original
            audio_after = await adapter.read_slice(audio_location, 0, len(b"audio-bytes"))
            assert hashlib.sha256(audio_after).hexdigest() == audio_sha256
        finally:
            await adapter._gateway.shell(f"rm -f {quote(remote_playlist)} 2>/dev/null")
            await adapter._gateway.shell(f"rm -f {quote(remote_audio)} 2>/dev/null")
            await adapter._gateway.shell(f"rmdir {quote(remote_dir)} 2>/dev/null")
            await adapter.close()

    asyncio.run(scenario())


def _precondition(path: Path):
    from syncope.domain.devices.scan import FilePrecondition

    info = path.stat()
    return FilePrecondition.from_timestamp_ns(info.st_size, info.st_mtime_ns)


def _precondition_value(size: int, modified_at: datetime):
    from syncope.domain.devices.scan import FilePrecondition

    return FilePrecondition(size=size, modified_at=modified_at)


def test_create_missing_playlist_or_reports_unavailable(tmp_path: Path) -> None:
    adapter = make_adapter()
    root = os.environ["SYNCOPE_ANDROID_ROOT"].rstrip("/")
    token = uuid.uuid4().hex
    remote_dir = f"{root}/.syncope-create-{token}"
    remote_playlist = f"{remote_dir}/New.m3u8"
    location = DeviceLocation(DeviceId("hardware"), remote_playlist)
    content = b"#EXTM3U\nA.flac\n"

    async def scenario() -> None:
        publisher = adapter.playlist_publisher()
        try:
            await adapter._gateway.shell(f"mkdir -p {quote(remote_dir)} 2>/dev/null")
            supported = await publisher.supports_create(location)
            if supported:
                await publisher.create(location, content)
                published = await adapter.read_slice(location, 0, len(content))
                assert published == content
            else:
                with pytest.raises(PlaylistPublishRejected):
                    await publisher.create(location, content)
                assert await adapter._gateway.stat(remote_playlist) is None
        finally:
            await adapter._gateway.shell(f"rm -f {quote(remote_playlist)} 2>/dev/null")
            await adapter._gateway.shell(f"rmdir {quote(remote_dir)} 2>/dev/null")
            await adapter.close()

    asyncio.run(scenario())
