"""Local Windows atomic playlist replacement.

Only a same-directory temporary file is used. The target is replaced with
`os.replace` after a full write, fsync and mode preservation; failures clean the
temporary file and never fall back to copying, truncating or deleting audio.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import stat
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from syncope.application.playlists.sync_models import (
    PlaylistPublishRejected,
    PlaylistPublishUncertain,
    PlaylistReplaceRequest,
)
from syncope.domain.devices.models import Device, DeviceKind
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.paths import validate_playlist_location
from syncope.exceptions import DomainError
from syncope.infra.fs.windows import _win32


def _mtime(path: Path) -> datetime:
    return datetime.fromtimestamp(path.stat().st_mtime, UTC)


def _is_reparse(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    attributes = int(getattr(info, "st_file_attributes", 0))
    return path.is_symlink() or bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _matches(path: Path, expected: FilePrecondition) -> bool:
    info = path.stat()
    return info.st_size == expected.size and _mtime(path) == expected.modified_at


class WindowsPlaylistPublisher:
    """Windows-only publisher for a managed local playlist file."""

    def __init__(self, device: Device) -> None:
        self._device = device

    async def supports(self, location: DeviceLocation) -> bool:
        if self._device.kind is not DeviceKind.WINDOWS:
            return False
        if location.device_id != self._device.device_id:
            return False
        if not location.raw_path.lower().endswith(".m3u8"):
            return False
        if location.raw_path.startswith("\\\\"):
            return False
        if _is_reparse(Path(location.raw_path)) or _is_reparse(Path(location.raw_path).parent):
            return False
        try:
            validate_playlist_location(self._device, location)
        except DomainError:
            return False
        return True

    async def read(
        self,
        location: DeviceLocation,
        expected: FilePrecondition,
        *,
        max_bytes: int,
    ) -> bytes:
        return await asyncio.to_thread(self._read, location, expected, max_bytes)

    def _read(self, location: DeviceLocation, expected: FilePrecondition, max_bytes: int) -> bytes:
        path = Path(location.raw_path)
        if not _matches(path, expected):
            raise PlaylistPublishRejected("playlist no longer matches its precondition")
        if expected.size > max_bytes:
            raise PlaylistPublishRejected("playlist exceeds the read limit")
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise PlaylistPublishRejected(f"playlist cannot be read: {exc}") from exc
        if len(data) != expected.size:
            raise PlaylistPublishRejected("playlist size changed during reading")
        return data

    async def replace(self, request: PlaylistReplaceRequest) -> None:
        await asyncio.to_thread(self._replace, request)

    def _replace(self, request: PlaylistReplaceRequest) -> None:
        if self._device.kind is not DeviceKind.WINDOWS:
            raise PlaylistPublishRejected("local publisher supports Windows playlists only")
        try:
            validate_playlist_location(self._device, request.location)
        except DomainError as exc:
            raise PlaylistPublishRejected(str(exc)) from exc
        target = Path(request.location.raw_path)
        if target.is_absolute() is False or request.location.raw_path.startswith("\\\\"):
            raise PlaylistPublishRejected("playlist path is not a supported local volume path")
        if _is_reparse(target) or _is_reparse(target.parent):
            raise PlaylistPublishRejected("playlist path crosses a reparse point")
        if not _matches(target, request.expected):
            raise PlaylistPublishRejected("playlist no longer matches its precondition")
        original_mode = stat.S_IMODE(target.stat().st_mode)
        handle, temp_name = tempfile.mkstemp(
            prefix=".syncope-playlist-",
            suffix=".tmp",
            dir=target.parent,
        )
        temp_path = Path(temp_name)
        replaced = False
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(request.output)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temp_path, original_mode)
            if not _matches(target, request.expected):
                raise PlaylistPublishRejected("playlist changed before replacement")
            stage = _win32.open_path(
                str(temp_path),
                _win32.DELETE | _win32.FILE_WRITE_DATA | _win32.FILE_READ_ATTRIBUTES | _win32.SYNCHRONIZE,
                0,
                _win32.OPEN_EXISTING,
                _win32.FILE_ATTRIBUTE_NORMAL,
            )
            try:
                _win32.rename_replacing(stage, str(target))
            finally:
                _win32.close_quietly(stage)
            replaced = True
            with contextlib.suppress(OSError):
                directory = os.open(target.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except PlaylistPublishRejected:
            raise
        except OSError as exc:
            if replaced:
                raise PlaylistPublishUncertain(f"playlist was replaced but could not be synced: {exc}") from exc
            raise PlaylistPublishRejected(f"playlist replacement failed: {exc}") from exc
        finally:
            if not replaced:
                with contextlib.suppress(OSError):
                    temp_path.unlink(missing_ok=True)


__all__ = ["WindowsPlaylistPublisher"]
