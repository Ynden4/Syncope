"""Windows reader: verified handle, metadata/hash and containment checks."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath

import pytest

from factories.application import make_entry
from factories.audio import write_wav
from syncope.application.catalog.errors import CatalogUnsafePathError
from syncope.domain.catalog.models import AudioFileObservation
from syncope.domain.devices.models import DeviceRoot
from syncope.domain.paths.models import DeviceLocation
from syncope.infra.fs.windows import _paths, _win32
from syncope.infra.fs.windows.catalog import WindowsCatalogFileReader

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows filesystem adapter")
NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


def observation(entry, path: Path) -> AudioFileObservation:
    assert entry.device is not None
    handle, info, chain = _paths.open_device_file(
        entry.device,
        PureWindowsPath(str(path)),
        access=_win32.FILE_READ_ATTRIBUTES | _win32.SYNCHRONIZE,
        share=_win32.FILE_SHARE_READ,
    )
    _win32.close_quietly(handle)
    _win32.close_all_quietly(chain)
    return AudioFileObservation(
        location=DeviceLocation(device_id=entry.device_id, raw_path=str(path)),
        extension="wav",
        size=info.size,
        modified_at=info.modified_at,
    )


async def test_windows_reader_parses_and_hashes_without_writing(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    path = write_wav(root / "song.wav")
    entry = make_entry(roots=(DeviceRoot(raw=str(root), slot="music"),))
    assert entry.device is not None
    before = path.read_bytes()
    reader = WindowsCatalogFileReader(entry.device)
    async with reader.open_session(observation(entry, path), max_file_bytes=1_000_000) as session:
        metadata = await session.metadata()
        hashes = await session.hashes(fast_hash_bytes=4, full_hash_enabled=True)
    assert metadata.ok and metadata.metadata is not None
    assert metadata.metadata.duration.value == 1
    assert hashes.fast is not None and hashes.full is not None
    assert path.read_bytes() == before
    await reader.aclose()


async def test_windows_reader_rejects_location_outside_roots(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    root.mkdir()
    entry = make_entry(roots=(DeviceRoot(raw=str(root), slot="music"),))
    assert entry.device is not None
    outside = tmp_path / "outside.wav"
    write_wav(outside)
    reader = WindowsCatalogFileReader(entry.device)
    outside_observation = AudioFileObservation(
        location=DeviceLocation(device_id=entry.device_id, raw_path=str(outside)),
        extension="wav",
        size=1,
        modified_at=NOW,
    )
    with pytest.raises(CatalogUnsafePathError):
        async with reader.open_session(outside_observation, max_file_bytes=1_000_000):
            pass
    await reader.aclose()
