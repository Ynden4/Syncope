"""Android reader: single pull, targeted re-observation and temp cleanup."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from factories.audio import flac_bytes, write_wav
from syncope.application.catalog.errors import (
    CatalogOversizedFileError,
    CatalogSourceChangedError,
)
from syncope.domain.catalog.models import AudioFileObservation, TagMode
from syncope.domain.devices.models import DeviceId, DeviceKind
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.snapshots.models import DeviceSnapshot, SnapshotResult, SnapshotScopeKind, TrackSnapshot
from syncope.infra.adb.catalog import AndroidCatalogFileReader

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
RAW = "/storage/emulated/0/Music/song.wav"


class FakeAndroidDevice:
    def __init__(self, payload: bytes, *, reobserved_size: int | None = None) -> None:
        self.payload = payload
        self.reobserved_size = reobserved_size
        self.pulls: list[Path] = []
        self.observations = 0

    async def pull(self, location: DeviceLocation, local: Path, *, expected) -> None:
        assert expected.size == len(self.payload)
        self.pulls.append(local)
        local.write_bytes(self.payload)

    async def take_snapshot_for(self, locations) -> SnapshotResult:
        self.observations += 1
        location = locations[0]
        size = len(self.payload) if self.reobserved_size is None else self.reobserved_size
        entry = TrackSnapshot(location=location, size=size, modified_at=NOW)
        snapshot = DeviceSnapshot(
            device_id=location.device_id,
            taken_at=NOW,
            entries=(entry,),
            kind=DeviceKind.ANDROID,
            scope=(location.raw_path,),
            scope_kind=SnapshotScopeKind.LOCATIONS,
            complete=True,
        )
        return SnapshotResult(snapshot=snapshot)


def observation(size: int) -> AudioFileObservation:
    return AudioFileObservation(
        location=DeviceLocation(device_id=DeviceId("phone"), raw_path=RAW),
        extension="wav",
        size=size,
        modified_at=NOW,
    )


def payload(tmp_path: Path) -> bytes:
    return write_wav(tmp_path / "source.wav").read_bytes()


async def test_android_reader_pulls_once_and_cleans_temporary_file(tmp_path: Path) -> None:
    data = payload(tmp_path)
    device = FakeAndroidDevice(data)
    tmp_root = tmp_path / "tmp"
    reader = AndroidCatalogFileReader(device, tmp_root=tmp_root, max_cache_bytes=100_000)
    async with reader.open_session(observation(len(data)), max_file_bytes=100_000) as session:
        metadata = await session.metadata()
        hashes = await session.hashes(fast_hash_bytes=4, full_hash_enabled=True)
        assert metadata.ok and metadata.metadata is not None
        assert metadata.metadata.duration.value == 1
        assert hashes.fast is not None and hashes.full is not None
        staging = device.pulls[0]
        assert staging.exists() and staging.suffix == ".wav"
    assert not staging.exists()
    await reader.aclose()
    assert not list(tmp_root.glob("syncope-catalog-*"))
    assert device.observations == 1


async def test_android_reader_rejects_oversized_file_before_pull(tmp_path: Path) -> None:
    data = payload(tmp_path)
    device = FakeAndroidDevice(data)
    reader = AndroidCatalogFileReader(device, tmp_root=tmp_path / "tmp", max_cache_bytes=100_000)
    with pytest.raises(CatalogOversizedFileError):
        async with reader.open_session(observation(len(data)), max_file_bytes=1):
            pass
    assert device.pulls == []
    await reader.aclose()


async def test_android_reader_rejects_source_changed_after_pull(tmp_path: Path) -> None:
    data = payload(tmp_path)
    device = FakeAndroidDevice(data, reobserved_size=len(data) + 1)
    reader = AndroidCatalogFileReader(device, tmp_root=tmp_path / "tmp", max_cache_bytes=100_000)
    with pytest.raises(CatalogSourceChangedError):
        async with reader.open_session(observation(len(data)), max_file_bytes=100_000):
            pass
    assert device.pulls and not device.pulls[0].exists()
    await reader.aclose()


async def test_android_full_reader_passes_tag_mode_to_metadata(tmp_path: Path) -> None:
    data = flac_bytes(comments=("artist=Artist", "genre=Rock"))
    device = FakeAndroidDevice(data)
    reader = AndroidCatalogFileReader(
        device,
        tmp_root=tmp_path / "tmp",
        max_cache_bytes=100_000,
        tag_mode=TagMode.LENIENT,
    )
    flac = AudioFileObservation(
        location=DeviceLocation(device_id=DeviceId("phone"), raw_path="/storage/emulated/0/Music/song.flac"),
        extension="flac",
        size=len(data),
        modified_at=NOW,
    )
    async with reader.open_session(flac, max_file_bytes=100_000) as session:
        metadata = await session.metadata()
    assert metadata.ok and metadata.metadata is not None
    assert dict(metadata.metadata.tags.raw_tags)["genre"] == ("Rock",)
    await reader.aclose()
