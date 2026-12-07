"""Local Windows atomic playlist replacement.

The checked-handle read, creation and replacement bodies live in internal
modules; this module keeps the publisher facade and its behavior.
"""

from __future__ import annotations

import threading
from pathlib import Path, PureWindowsPath

from syncope.domain.devices.models import Device, DeviceKind
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.paths import validate_playlist_location
from syncope.domain.playlists.publish import PlaylistReplaceRequest
from syncope.exceptions import DomainError
from syncope.infra.fs._runtime import run_blocking
from syncope.infra.fs.windows import _paths, _win32
from syncope.infra.fs.windows._playlist_create import _verify_created_playlist, create_playlist_file
from syncope.infra.fs.windows._playlist_read import read_playlist_file
from syncope.infra.fs.windows._playlist_replace import _verify_replaced_playlist, replace_playlist_file


class WindowsPlaylistPublisher:
    """Windows-only publisher for one managed local playlist file."""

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
        path = PureWindowsPath(location.raw_path)
        if not path.drive or path.drive.startswith("\\\\"):
            return False
        if _win32.drive_type(path) in (_win32.DRIVE_UNKNOWN, _win32.DRIVE_REMOTE):
            return False
        local = Path(path)
        try:
            is_junction = getattr(local, "is_junction", lambda: False)
            if local.is_symlink() or is_junction() or not local.is_file():
                return False
        except OSError:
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
        return await run_blocking(lambda stop: self._read(location, expected, max_bytes, stop))

    def _read(
        self,
        location: DeviceLocation,
        expected: FilePrecondition,
        max_bytes: int,
        stop: threading.Event,
    ) -> bytes:
        return read_playlist_file(
            self._device,
            location,
            expected,
            max_bytes=max_bytes,
            stop=stop,
        )

    async def replace(self, request: PlaylistReplaceRequest) -> None:
        await run_blocking(lambda stop: self._replace(request, stop))

    async def supports_create(self, location: DeviceLocation) -> bool:
        """Whether a local path can be created with a checked no-replace rename."""
        if self._device.kind is not DeviceKind.WINDOWS:
            return False
        if location.device_id != self._device.device_id:
            return False
        if not location.raw_path.lower().endswith(".m3u8"):
            return False
        if location.raw_path.startswith("\\\\"):
            return False
        try:
            validate_playlist_location(self._device, location)
            path = _paths.validate_device_location(self._device, location)
        except DomainError:
            return False
        root = _paths.matching_root(self._device, path)
        if root is None or not Path(root.raw).exists():
            return False
        return _win32.drive_type(path) not in (_win32.DRIVE_UNKNOWN, _win32.DRIVE_REMOTE)

    async def create(self, target: DeviceLocation, content: bytes) -> None:
        """Create one absent playlist with a staged no-replace rename."""
        await run_blocking(lambda stop: self._create(target, content, stop))

    def _create(self, location: DeviceLocation, content: bytes, stop: threading.Event) -> None:
        create_playlist_file(self._device, location, content, stop)

    def _verify_created(self, target: PureWindowsPath, content: bytes) -> None:
        _verify_created_playlist(target, content, self._device)

    def _replace(self, request: PlaylistReplaceRequest, stop: threading.Event) -> None:
        replace_playlist_file(self._device, request, stop)

    def _verify_output(self, target: PureWindowsPath, request: PlaylistReplaceRequest) -> None:
        _verify_replaced_playlist(target, request, self._device)


__all__ = ["WindowsPlaylistPublisher"]
