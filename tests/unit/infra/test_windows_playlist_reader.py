"""Windows playlist reader: verified handle, precondition checks and cleanup."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath

import pytest

from factories.application import make_entry
from syncope.application.playlists.errors import (
    PlaylistSourceChangedError,
    PlaylistTooLargeError,
    PlaylistUnsafePathError,
)
from syncope.domain.devices.models import DeviceRoot
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.infra.fs.windows import _paths, _win32
from syncope.infra.fs.windows.playlists import WindowsPlaylistFileReader

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows filesystem adapter")
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def info_for(entry, path: Path):
    assert entry.device is not None
    handle, info, chain = _paths.open_device_file(
        entry.device,
        PureWindowsPath(str(path)),
        access=_win32.FILE_READ_ATTRIBUTES | _win32.SYNCHRONIZE,
        share=_win32.FILE_SHARE_READ,
    )
    _win32.close_quietly(handle)
    _win32.close_all_quietly(chain)
    return info


async def test_windows_playlist_reader_returns_verified_bytes(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    root.mkdir()
    path = root / "Mix.m3u8"
    payload = b"../Album/one.flac\n../Album/two.flac\n"
    path.write_bytes(payload)
    entry = make_entry(roots=(DeviceRoot(raw=str(root), slot="music"),))
    info = info_for(entry, path)
    location = DeviceLocation(device_id=entry.device_id, raw_path=str(path))
    assert entry.device is not None
    reader = WindowsPlaylistFileReader(entry.device)

    data = await reader.read(location, FilePrecondition(size=info.size, modified_at=info.modified_at), max_bytes=1000)
    assert data == payload
    await reader.aclose()


async def test_windows_playlist_reader_rejects_changed_file(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    root.mkdir()
    path = root / "Mix.m3u8"
    path.write_bytes(b"a\n")
    entry = make_entry(roots=(DeviceRoot(raw=str(root), slot="music"),))
    info = info_for(entry, path)
    location = DeviceLocation(device_id=entry.device_id, raw_path=str(path))
    assert entry.device is not None
    reader = WindowsPlaylistFileReader(entry.device)

    with pytest.raises(PlaylistSourceChangedError):
        await reader.read(location, FilePrecondition(size=info.size + 1, modified_at=info.modified_at), max_bytes=1000)
    await reader.aclose()


async def test_windows_playlist_reader_rejects_oversized_before_open(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    root.mkdir()
    path = root / "Mix.m3u8"
    path.write_bytes(b"a\n")
    entry = make_entry(roots=(DeviceRoot(raw=str(root), slot="music"),))
    location = DeviceLocation(device_id=entry.device_id, raw_path=str(path))
    assert entry.device is not None
    reader = WindowsPlaylistFileReader(entry.device)

    with pytest.raises(PlaylistTooLargeError):
        await reader.read(location, FilePrecondition(size=2, modified_at=NOW), max_bytes=1)
    await reader.aclose()


async def test_windows_playlist_reader_rejects_outside_root(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    root.mkdir()
    outside = tmp_path / "outside.m3u8"
    outside.write_bytes(b"a\n")
    entry = make_entry(roots=(DeviceRoot(raw=str(root), slot="music"),))
    location = DeviceLocation(device_id=entry.device_id, raw_path=str(outside))
    assert entry.device is not None
    reader = WindowsPlaylistFileReader(entry.device)

    with pytest.raises(PlaylistUnsafePathError):
        await reader.read(location, FilePrecondition(size=2, modified_at=NOW), max_bytes=1000)
    await reader.aclose()
