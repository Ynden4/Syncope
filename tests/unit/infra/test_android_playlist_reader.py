"""Android playlist reader: one pull, local byte check and private cleanup."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from syncope.application.playlists.errors import (
    PlaylistSourceChangedError,
    PlaylistTooLargeError,
    PlaylistTransportError,
)
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.infra.adb.errors import AdbTransportError
from syncope.infra.adb.playlists import AndroidPlaylistFileReader

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
RAW = "/storage/emulated/0/Music/Lists/Mix.m3u8"


class FakeAndroidDevice:
    def __init__(self, payload: bytes, *, error: Exception | None = None) -> None:
        self.payload = payload
        self.error = error
        self.pulls: list[Path] = []

    async def pull(self, location: DeviceLocation, local: Path, *, expected) -> None:
        self.pulls.append(local)
        if self.error is not None:
            raise self.error
        local.write_bytes(self.payload)


def location() -> DeviceLocation:
    return DeviceLocation(device_id=DeviceId("phone"), raw_path=RAW)


async def test_android_reader_pulls_once_and_cleans_staging_and_run_dir(tmp_path: Path) -> None:
    data = b"../Album/one.flac\n"
    device = FakeAndroidDevice(data)
    tmp_root = tmp_path / "tmp"
    reader = AndroidPlaylistFileReader(device, tmp_root=tmp_root, max_cache_bytes=100_000)

    result = await reader.read(location(), FilePrecondition(size=len(data), modified_at=NOW), max_bytes=100_000)
    assert result == data
    assert len(device.pulls) == 1 and not device.pulls[0].exists()
    await reader.aclose()
    assert not list(tmp_root.glob("syncope-playlists-*"))


async def test_android_reader_rejects_oversized_before_pull(tmp_path: Path) -> None:
    device = FakeAndroidDevice(b"x")
    reader = AndroidPlaylistFileReader(device, tmp_root=tmp_path / "tmp", max_cache_bytes=100_000)
    with pytest.raises(PlaylistTooLargeError):
        await reader.read(location(), FilePrecondition(size=2, modified_at=NOW), max_bytes=1)
    assert device.pulls == []
    await reader.aclose()


async def test_android_reader_rejects_local_size_mismatch(tmp_path: Path) -> None:
    device = FakeAndroidDevice(b"different")
    reader = AndroidPlaylistFileReader(device, tmp_root=tmp_path / "tmp", max_cache_bytes=100_000)
    with pytest.raises(PlaylistSourceChangedError):
        await reader.read(location(), FilePrecondition(size=1, modified_at=NOW), max_bytes=100_000)
    assert device.pulls and not device.pulls[0].exists()
    await reader.aclose()


async def test_android_transport_loss_is_not_a_file_diagnostic(tmp_path: Path) -> None:
    device = FakeAndroidDevice(b"", error=AdbTransportError("session lost"))
    reader = AndroidPlaylistFileReader(device, tmp_root=tmp_path / "tmp", max_cache_bytes=100_000)
    with pytest.raises(PlaylistTransportError):
        await reader.read(location(), FilePrecondition(size=0, modified_at=NOW), max_bytes=100_000)
    await reader.aclose()
