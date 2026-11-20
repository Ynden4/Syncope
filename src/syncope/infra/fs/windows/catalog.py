"""Verified Windows catalog reader (ADR-0022, ADR-0027).

Metadata and hashes are read through the existing Win32 handle pinning and
reparse-point checks. The raw path is never passed to a plain `open`: the
opened object is verified against the requested path, and its size/mtime are
rechecked after hashing.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import PureWindowsPath
from typing import BinaryIO

from syncope.application.catalog.errors import (
    CatalogFileError,
    CatalogReadError,
    CatalogSourceChangedError,
    CatalogUnsafePathError,
)
from syncope.application.catalog.ports import CatalogFileSessionProtocol
from syncope.domain.catalog.models import (
    AudioFileObservation,
    CatalogDiagnostic,
    CatalogDiagnosticKind,
    HashOutcome,
    MetadataResult,
    TagMode,
)
from syncope.domain.devices.models import Device
from syncope.infra.fs.errors import DeviceOperationCancelledError, WindowsDeviceError
from syncope.infra.fs.windows import _paths, _win32
from syncope.infra.hashing.service import compute_hashes
from syncope.infra.metadata.mutagen_reader import parse_metadata

_O_BINARY = int(getattr(os, "O_BINARY", 0))


class _FdStream:
    """Minimal seekable binary stream over an owned CRT descriptor."""

    def __init__(self, descriptor: int) -> None:
        self._descriptor = descriptor

    def read(self, size: int) -> bytes:
        return os.read(self._descriptor, size)

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        return os.lseek(self._descriptor, offset, whence)


class _WindowsCatalogSession:
    def __init__(
        self,
        handle: _win32.Handle,
        descriptor: int,
        chain: list[_win32.Handle],
        observation: AudioFileObservation,
        *,
        filename: str,
        chunk_bytes: int,
        tag_mode: TagMode,
    ) -> None:
        self._handle = handle
        self._descriptor = descriptor
        self._chain = chain
        self._observation = observation
        self._filename = filename
        self._chunk_bytes = chunk_bytes
        self._tag_mode = tag_mode
        self._closed = False

    async def metadata(self) -> MetadataResult:
        return await asyncio.to_thread(self._metadata_sync)

    def _metadata_sync(self) -> MetadataResult:
        duplicate = os.dup(self._descriptor)
        try:
            with os.fdopen(duplicate, "rb") as fileobj:
                return parse_metadata(
                    fileobj,
                    filename=self._filename,
                    path=self._observation.location.raw_path,
                    tag_mode=self._tag_mode,
                )
        except OSError as exc:
            raise CatalogReadError(f"cannot read metadata ({type(exc).__name__})") from exc

    async def hashes(self, *, fast_hash_bytes: int | None, full_hash_enabled: bool) -> HashOutcome:
        return await asyncio.to_thread(self._hash_sync, fast_hash_bytes, full_hash_enabled)

    def _hash_sync(self, fast_hash_bytes: int | None, full_hash_enabled: bool) -> HashOutcome:
        stream: BinaryIO = _FdStream(self._descriptor)  # type: ignore[assignment]
        stream.seek(0)
        try:
            outcome = compute_hashes(
                stream,
                size=self._observation.size,
                fast_hash_bytes=fast_hash_bytes,
                full_hash_enabled=full_hash_enabled,
                chunk_bytes=self._chunk_bytes,
            )
        except OSError as exc:
            info = _win32.file_info(self._handle)
            if info.size != self._observation.size or info.modified_at != self._observation.modified_at:
                raise CatalogSourceChangedError("file changed while it was being read") from exc
            return HashOutcome(
                diagnostics=(
                    CatalogDiagnostic(
                        path=self._observation.location.raw_path,
                        kind=CatalogDiagnosticKind.HASH_ERROR,
                        message=f"cannot hash file ({type(exc).__name__})",
                    ),
                )
            )
        info = _win32.file_info(self._handle)
        if info.size != self._observation.size or info.modified_at != self._observation.modified_at:
            raise CatalogSourceChangedError("file changed while it was being read")
        return outcome

    def close_sync(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(OSError):
            os.close(self._descriptor)
        _win32.close_all_quietly(self._chain)


class WindowsCatalogFileReader:
    """Per-scan reader over one Windows device descriptor."""

    def __init__(
        self,
        device: Device,
        *,
        chunk_bytes: int = 1024 * 1024,
        tag_mode: TagMode = TagMode.NORMAL,
    ) -> None:
        if chunk_bytes <= 0:
            raise ValueError("chunk_bytes must be positive")
        self._device = device
        self._chunk_bytes = chunk_bytes
        self._tag_mode = tag_mode

    @asynccontextmanager
    async def open_session(
        self,
        observation: AudioFileObservation,
        *,
        max_file_bytes: int,
    ) -> AsyncIterator[CatalogFileSessionProtocol]:
        try:
            path = _paths.validate_device_location(self._device, observation.location)
        except WindowsDeviceError as exc:
            raise CatalogUnsafePathError(str(exc)) from exc
        try:
            handle, info, chain = await asyncio.to_thread(self._open, path)
        except DeviceOperationCancelledError:
            raise
        except WindowsDeviceError as exc:
            raise CatalogFileError(str(exc)) from exc
        if info.size != observation.size or info.modified_at != observation.modified_at:
            _win32.close_quietly(handle)
            _win32.close_all_quietly(chain)
            raise CatalogSourceChangedError("file no longer matches the enumeration facts")
        try:
            descriptor = _win32.to_fd(handle, os.O_RDONLY | _O_BINARY)
        except BaseException:
            _win32.close_quietly(handle)
            _win32.close_all_quietly(chain)
            raise
        session = _WindowsCatalogSession(
            handle,
            descriptor,
            chain,
            observation,
            filename=PureWindowsPath(observation.location.raw_path).name,
            chunk_bytes=self._chunk_bytes,
            tag_mode=self._tag_mode,
        )
        try:
            yield session
        finally:
            await asyncio.to_thread(session.close_sync)

    def _open(self, path: PureWindowsPath) -> tuple[_win32.Handle, _win32.FileInfo, list[_win32.Handle]]:
        return _paths.open_device_file(
            self._device,
            path,
            access=_win32.FILE_READ_DATA | _win32.FILE_READ_ATTRIBUTES | _win32.SYNCHRONIZE,
            share=_win32.FILE_SHARE_READ,
        )

    async def aclose(self) -> None:
        return None


__all__ = ["WindowsCatalogFileReader"]
