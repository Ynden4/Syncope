"""Android partial metadata reader: range reads, budget and source checks."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from factories.audio import write_wav
from syncope.application.catalog.errors import (
    CatalogPartialReadLimitError,
    CatalogPartialReadUnsupportedError,
    CatalogSourceChangedError,
)
from syncope.domain.catalog.models import AudioFileObservation, CatalogDiagnosticKind, TagMode
from syncope.domain.devices.models import DeviceId, DeviceKind
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.snapshots.models import DeviceSnapshot, SnapshotResult, SnapshotScopeKind, TrackSnapshot
from syncope.infra.adb.catalog import AndroidSliceCatalogFileReader
from syncope.infra.adb.errors import AdbUnsupportedCapabilityError
from syncope.infra.adb.range_reader import BlockCachedRangeFile

NOW = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
RAW = "/storage/emulated/0/Music/song.wav"


class FakeSliceDevice:
    def __init__(
        self,
        payload: bytes,
        *,
        unsupported: bool = False,
        changed_before: bool = False,
        changed_after: bool = False,
    ) -> None:
        self.payload = payload
        self.unsupported = unsupported
        self.changed_before = changed_before
        self.changed_after = changed_after
        self.reads: list[tuple[int, int]] = []
        self.observations = 0
        self.pulls = 0

    async def pull(self, *args: object, **kwargs: object) -> None:
        self.pulls += 1
        raise AssertionError("partial mode must not pull the file")

    async def read_slice(self, location: DeviceLocation, offset: int, size: int) -> bytes:
        if self.unsupported:
            raise AdbUnsupportedCapabilityError("device lacks the dd shell tool")
        self.reads.append((offset, size))
        return self.payload[offset : offset + size]

    async def take_snapshot_for(self, locations) -> SnapshotResult:
        self.observations += 1
        location = next(iter(locations))
        size = len(self.payload)
        if self.changed_before and self.observations == 1:
            size += 1
        if self.changed_after and self.observations > 1:
            size += 1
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


def location() -> DeviceLocation:
    return DeviceLocation(device_id=DeviceId("phone"), raw_path=RAW)


def payload(tmp_path: Path) -> bytes:
    return write_wav(tmp_path / "source.wav").read_bytes()


def reader(device: FakeSliceDevice, *, max_bytes: int = 1024 * 1024) -> AndroidSliceCatalogFileReader:
    return AndroidSliceCatalogFileReader(
        device,
        max_bytes=max_bytes,
        chunk_bytes=64 * 1024,
        tag_mode=TagMode.NORMAL,
    )


async def test_partial_reader_never_pulls_and_uses_one_source(tmp_path: Path) -> None:
    data = payload(tmp_path)
    device = FakeSliceDevice(data)
    instance = reader(device)
    async with instance.open_session(observation(len(data)), max_file_bytes=1) as session:
        metadata = await session.metadata()
        hashes = await session.hashes(fast_hash_bytes=16, full_hash_enabled=True)

    assert device.pulls == 0
    assert device.observations == 2
    assert metadata.ok and metadata.metadata is not None
    assert metadata.metadata.duration.value == 1
    assert hashes.fast is not None
    assert hashes.fast.digest == hashlib.sha256(data[:16]).hexdigest()
    assert hashes.fast.hashed_bytes == 16
    assert hashes.full is None
    assert any(item.kind is CatalogDiagnosticKind.FULL_HASH_SKIPPED for item in hashes.diagnostics)


async def test_partial_reader_budget_overrun_raises_limit(tmp_path: Path) -> None:
    data = write_wav(tmp_path / "large.wav", frames=40000, framerate=8000).read_bytes()
    assert len(data) > 64 * 1024
    device = FakeSliceDevice(data)
    instance = reader(device, max_bytes=64 * 1024)
    with pytest.raises(CatalogPartialReadLimitError):
        async with instance.open_session(observation(len(data)), max_file_bytes=1) as session:
            await session.metadata()


async def test_partial_reader_ignores_max_file_bytes(tmp_path: Path) -> None:
    data = write_wav(tmp_path / "large.wav", frames=40000, framerate=8000).read_bytes()
    assert len(data) > 64 * 1024
    device = FakeSliceDevice(data)
    instance = reader(device, max_bytes=1024 * 1024)
    async with instance.open_session(observation(len(data)), max_file_bytes=1) as session:
        metadata = await session.metadata()
    assert metadata.ok and metadata.metadata is not None
    assert device.pulls == 0


async def test_partial_reader_reports_unsupported_slice(tmp_path: Path) -> None:
    data = payload(tmp_path)
    instance = reader(FakeSliceDevice(data, unsupported=True))
    with pytest.raises(CatalogPartialReadUnsupportedError):
        async with instance.open_session(observation(len(data)), max_file_bytes=1024) as session:
            await session.metadata()


async def test_partial_reader_detects_source_changed_before(tmp_path: Path) -> None:
    data = payload(tmp_path)
    instance = reader(FakeSliceDevice(data, changed_before=True))
    with pytest.raises(CatalogSourceChangedError):
        async with instance.open_session(observation(len(data)), max_file_bytes=1024):
            pass


async def test_partial_reader_detects_source_changed_after(tmp_path: Path) -> None:
    data = payload(tmp_path)
    instance = reader(FakeSliceDevice(data, changed_after=True))
    with pytest.raises(CatalogSourceChangedError):
        async with instance.open_session(observation(len(data)), max_file_bytes=1024) as session:
            await session.metadata()


async def test_range_file_caches_blocks_and_prefetches() -> None:
    data = bytes(range(12))
    device = FakeSliceDevice(data)
    stream = BlockCachedRangeFile(
        device,
        location(),
        size=len(data),
        block_bytes=4,
        max_bytes=100,
        loop=asyncio.get_running_loop(),
    )

    def read_all() -> bytes:
        assert stream.read(1) == b"\x00"
        assert device.reads == [(0, 4), (4, 4)]
        rest = b"".join(stream.read(1) for _ in range(11))
        return b"\x00" + rest

    assert await asyncio.to_thread(read_all) == data
    assert device.reads == [(0, 4), (4, 4), (8, 4)]


async def test_range_file_budget_is_shared_across_reads() -> None:
    data = bytes(range(12))
    device = FakeSliceDevice(data)
    stream = BlockCachedRangeFile(
        device,
        location(),
        size=len(data),
        block_bytes=4,
        max_bytes=4,
        loop=asyncio.get_running_loop(),
    )

    def read_past_budget() -> None:
        assert stream.read(1) == b"\x00"
        assert device.reads == [(0, 4)]
        with pytest.raises(CatalogPartialReadLimitError):
            stream.read(8)

    await asyncio.to_thread(read_past_budget)
