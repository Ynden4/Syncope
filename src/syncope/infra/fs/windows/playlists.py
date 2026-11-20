"""Verified Windows playlist reader.

The file is opened through the existing Win32 handle pinning and reparse-point
checks. The raw path is never passed to a plain `open`; size/mtime are checked
against the enumeration facts before and after the bounded read, and every
descriptor/handle/chain is closed on success, error and cancellation.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from pathlib import PureWindowsPath

from syncope.application.playlists.errors import (
    PlaylistReadError,
    PlaylistSourceChangedError,
    PlaylistTooLargeError,
    PlaylistUnsafePathError,
)
from syncope.domain.devices.models import Device
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.infra.fs.errors import DeviceOperationCancelledError, WindowsDeviceError
from syncope.infra.fs.windows import _paths, _win32

_O_BINARY = int(getattr(os, "O_BINARY", 0))
_READ_CHUNK = 1024 * 1024


class WindowsPlaylistFileReader:
    """Per-scan reader over one Windows device descriptor."""

    def __init__(self, device: Device) -> None:
        self._device = device

    async def read(
        self,
        location: DeviceLocation,
        expected: FilePrecondition,
        *,
        max_bytes: int,
    ) -> bytes:
        """Return the whole verified file or raise a typed per-file error."""
        if expected.size > max_bytes:
            raise PlaylistTooLargeError(f"playlist exceeds the {max_bytes}-byte limit")
        try:
            path = _paths.validate_device_location(self._device, location)
        except WindowsDeviceError as exc:
            raise PlaylistUnsafePathError(str(exc)) from exc
        try:
            handle, info, chain = await asyncio.to_thread(self._open, path)
        except DeviceOperationCancelledError:
            raise
        except WindowsDeviceError as exc:
            raise PlaylistReadError(str(exc)) from exc
        if info.size != expected.size or info.modified_at != expected.modified_at:
            _win32.close_quietly(handle)
            _win32.close_all_quietly(chain)
            raise PlaylistSourceChangedError("playlist no longer matches the enumeration facts")
        try:
            descriptor = _win32.to_fd(handle, os.O_RDONLY | _O_BINARY)
        except BaseException:
            _win32.close_quietly(handle)
            _win32.close_all_quietly(chain)
            raise
        try:
            return await self._read_bounded(descriptor, handle, expected, max_bytes)
        finally:
            await self._close_quietly(descriptor, chain)

    def _open(self, path: PureWindowsPath) -> tuple[_win32.Handle, _win32.FileInfo, list[_win32.Handle]]:
        return _paths.open_device_file(
            self._device,
            path,
            access=_win32.FILE_READ_DATA | _win32.FILE_READ_ATTRIBUTES | _win32.SYNCHRONIZE,
            share=_win32.FILE_SHARE_READ,
        )

    @staticmethod
    def _read_sync(
        descriptor: int,
        handle: _win32.Handle,
        expected: FilePrecondition,
        max_bytes: int,
    ) -> bytes:
        before = _win32.file_info(handle)
        if before.size != expected.size or before.modified_at != expected.modified_at:
            raise PlaylistSourceChangedError("playlist changed before it was read")
        os.lseek(descriptor, 0, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(descriptor, min(_READ_CHUNK, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        after = _win32.file_info(handle)
        if after.size != expected.size or after.modified_at != expected.modified_at:
            raise PlaylistSourceChangedError("playlist changed while it was being read")
        data = b"".join(chunks)
        if len(data) > max_bytes:
            raise PlaylistTooLargeError(f"playlist exceeds the {max_bytes}-byte limit")
        return data

    @classmethod
    async def _read_bounded(
        cls,
        descriptor: int,
        handle: _win32.Handle,
        expected: FilePrecondition,
        max_bytes: int,
    ) -> bytes:
        task = asyncio.create_task(asyncio.to_thread(cls._read_sync, descriptor, handle, expected, max_bytes))
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            with contextlib.suppress(BaseException):
                task.result()
            raise asyncio.CancelledError
        return task.result()

    @staticmethod
    def _close_sync(descriptor: int, chain: list[_win32.Handle]) -> None:
        with contextlib.suppress(OSError):
            os.close(descriptor)
        _win32.close_all_quietly(chain)

    @classmethod
    async def _close_quietly(cls, descriptor: int, chain: list[_win32.Handle]) -> None:
        task = asyncio.create_task(asyncio.to_thread(cls._close_sync, descriptor, chain))
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        with contextlib.suppress(BaseException):
            task.result()

    async def aclose(self) -> None:
        return None


__all__ = ["WindowsPlaylistFileReader"]
