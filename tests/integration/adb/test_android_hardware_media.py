"""Opt-in round-trip checks over a real local media directory."""

from __future__ import annotations

import asyncio
import hashlib
import os
import uuid
from pathlib import Path, PurePosixPath

import pytest

from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot
from syncope.domain.devices.scan import FilePrecondition, ScanIssueKind
from syncope.domain.paths.models import CanonicalPath, DeviceLocation, RelativePath
from syncope.infra.adb._shell import quote
from syncope.infra.adb._time import datetime_to_epoch_seconds, normalize_seconds
from syncope.infra.adb.android_device import AndroidDevice

pytestmark = [
    pytest.mark.hardware,
    pytest.mark.skipif(
        not os.environ.get("SYNCOPE_ANDROID_SERIAL")
        or not os.environ.get("SYNCOPE_ANDROID_ROOT")
        or not os.environ.get("SYNCOPE_HARDWARE_MEDIA_DIR"),
        reason=(
            "set SYNCOPE_ANDROID_SERIAL, SYNCOPE_ANDROID_ROOT and "
            "SYNCOPE_HARDWARE_MEDIA_DIR to run real-media hardware checks"
        ),
    ),
]

SLOT = "hardware"


def make_adapter() -> AndroidDevice:
    root = DeviceRoot(raw=os.environ["SYNCOPE_ANDROID_ROOT"], slot=SLOT)
    device = Device(
        device_id=DeviceId(SLOT),
        kind=DeviceKind.ANDROID,
        roots=(root,),
        target_root=root,
    )
    return AndroidDevice(device, serial=os.environ["SYNCOPE_ANDROID_SERIAL"])


def make_precondition(path: Path) -> FilePrecondition:
    stat = path.stat()
    return FilePrecondition.from_timestamp_ns(stat.st_size, stat.st_mtime_ns)


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def read_range(path: Path, offset: int, size: int) -> bytes:
    with path.open("rb") as stream:
        stream.seek(offset)
        return stream.read(size)


def slice_ranges(size: int) -> tuple[tuple[int, int], ...]:
    if size == 0:
        return ()
    offsets = {0, size // 2, max(0, size - 64)}
    return tuple((offset, min(64, size - offset)) for offset in sorted(offsets))


def test_real_media_round_trip(tmp_path: Path) -> None:
    media_root = Path(os.environ["SYNCOPE_HARDWARE_MEDIA_DIR"])
    if not media_root.is_dir():
        pytest.skip(f"media directory is unavailable: {media_root}")
    sources = sorted(
        (path for path in media_root.rglob("*") if path.is_file()),
        key=lambda path: path.relative_to(media_root).as_posix(),
    )
    if not sources:
        pytest.skip(f"media directory contains no files: {media_root}")

    adapter = make_adapter()
    root = os.environ["SYNCOPE_ANDROID_ROOT"].rstrip("/")
    remote_relative = f"media-{uuid.uuid4().hex}"
    remote_dir = f"{root}/{remote_relative}"
    downloaded = tmp_path / "downloaded"
    downloaded.mkdir()
    remote_entries: dict[Path, tuple[DeviceLocation, FilePrecondition]] = {}

    async def scenario() -> None:
        try:
            for source in sources:
                relative = source.relative_to(media_root).as_posix()
                location = DeviceLocation(device_id=DeviceId(SLOT), raw_path=f"{remote_dir}/{relative}")
                source_state = make_precondition(source)
                await adapter.push(source, location, expected=source_state)
                assert await adapter.exists(location) is True

                snapshot = await adapter.take_snapshot_for([location])
                assert snapshot.snapshot.complete is True
                entry = snapshot.snapshot.entries[0]
                remote_state = FilePrecondition(size=entry.size, modified_at=entry.modified_at)
                assert remote_state.size == source_state.size
                assert remote_state.modified_at == normalize_seconds(source_state.modified_at)
                for offset, size in slice_ranges(source_state.size):
                    assert await adapter.read_slice(location, offset, size) == read_range(source, offset, size)
                remote_entries[source] = (location, remote_state)

            listing = await adapter.take_snapshot(
                CanonicalPath(slot=SLOT, path=RelativePath(PurePosixPath(remote_relative)))
            )
            assert len(listing.snapshot.entries) == len(sources)
            assert all(
                issue.kind is ScanIssueKind.IO_ERROR and "does not confirm" in issue.message for issue in listing.issues
            )
            listed = {entry.location.raw_path: entry for entry in listing.snapshot.entries}
            for source in sources:
                location, remote_state = remote_entries[source]
                entry = listed[location.raw_path]
                assert entry.size == remote_state.size
                assert entry.modified_at == remote_state.modified_at

            for source, (location, remote_state) in remote_entries.items():
                destination = downloaded / source.relative_to(media_root)
                await adapter.pull(location, destination, expected=remote_state)
                assert destination.stat().st_size == remote_state.size
                assert int(destination.stat().st_mtime) == datetime_to_epoch_seconds(remote_state.modified_at)
                assert digest(destination) == digest(source)
                await adapter.remove(location, expected=remote_state)
                assert await adapter.exists(location) is False
        finally:
            await adapter._gateway.shell(f"rm -rf {quote(remote_dir)}")
            await adapter.close()

    asyncio.run(scenario())
