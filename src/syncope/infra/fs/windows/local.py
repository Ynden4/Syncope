"""Reusable safe Windows-local file primitives for device transports.

The functions in this module own every handle they create. They are deliberately
independent of device roots, canonical slots and Android path mapping: callers
validate their own namespace and then use these primitives to move bytes.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from syncope.domain.devices.scan import FilePrecondition
from syncope.infra.fs.errors import (
    DeviceAlreadyExistsError,
    DeviceIOError,
    DeviceNotFoundError,
    DevicePreconditionError,
)
from syncope.infra.fs.windows import _paths, _win32

_O_BINARY = int(getattr(os, "O_BINARY", 0))
_TEMP_ATTEMPTS = 4


class _LocalWorker:
    """Single-owner worker used to keep blocking local I/O off the event loop."""

    def __init__(self, prefix: str) -> None:
        """Create a single-owner executor with a descriptive thread prefix."""
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=prefix)
        self._closed = False

    async def call[T](self, function: Callable[..., T], *args: object) -> T:
        """Run one blocking call and wait for it even when cancellation arrives."""
        future = self._executor.submit(function, *args)
        cancelled = False
        while True:
            try:
                result = await asyncio.shield(asyncio.wrap_future(future))
                break
            except asyncio.CancelledError:
                cancelled = True
                if future.done():
                    result = future.result()
                    break
                continue
        if cancelled:
            raise asyncio.CancelledError
        return result

    async def close(self) -> None:
        """Wait for the worker thread and release the executor."""
        if self._closed:
            return
        self._closed = True
        await asyncio.to_thread(self._executor.shutdown, wait=True, cancel_futures=False)


def _write_all(fd: int, data: bytes) -> None:
    """Write every byte to a descriptor, rejecting short writes."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise DeviceIOError("short write to a local temporary file")
        view = view[written:]


def create_temp_file(parent: PureWindowsPath) -> tuple[PureWindowsPath, _win32.Handle]:
    """Create a uniquely named temporary file in a checked directory."""
    for _ in range(_TEMP_ATTEMPTS):
        path = parent / f".syncope-{uuid4().hex}.tmp"
        try:
            handle = _win32.open_path(
                path,
                _win32.FILE_WRITE_DATA
                | _win32.FILE_WRITE_ATTRIBUTES
                | _win32.FILE_READ_ATTRIBUTES
                | _win32.DELETE
                | _win32.SYNCHRONIZE,
                _win32.FILE_SHARE_READ,
                _win32.CREATE_NEW,
                _win32.FILE_ATTRIBUTE_NORMAL,
            )
        except OSError as error:
            typed = _paths.translate_os_error(error, str(path))
            if isinstance(typed, DeviceAlreadyExistsError):
                continue
            raise typed from error
        return path, handle
    raise DeviceAlreadyExistsError("could not allocate a unique temporary file")


def delete_quietly(path: PureWindowsPath) -> None:
    """Best-effort deletion of a path known to be owned by one operation."""
    try:
        handle = _win32.open_path(
            path,
            _win32.DELETE | _win32.FILE_READ_ATTRIBUTES,
            _win32.FILE_SHARE_READ | _win32.FILE_SHARE_WRITE | _win32.FILE_SHARE_DELETE,
            _win32.OPEN_EXISTING,
            _win32.FILE_FLAG_OPEN_REPARSE_POINT,
        )
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            _win32.delete_on_close(handle)
    finally:
        _win32.close_quietly(handle)


def target_exists(path: PureWindowsPath) -> bool:
    """Whether a local destination object already exists (links included)."""
    try:
        handle = _win32.open_path(
            path,
            _win32.FILE_READ_ATTRIBUTES,
            _win32.FILE_SHARE_READ | _win32.FILE_SHARE_WRITE,
            _win32.OPEN_EXISTING,
            _win32.FILE_FLAG_BACKUP_SEMANTICS | _win32.FILE_FLAG_OPEN_REPARSE_POINT,
        )
    except OSError as error:
        typed = _paths.translate_os_error(error, str(path))
        if isinstance(typed, DeviceNotFoundError):
            return False
        raise typed from error
    _win32.close_quietly(handle)
    return True


class LocalSource:
    """An opened regular local source file with an exact precondition guard."""

    def __init__(
        self,
        path: PureWindowsPath,
        handle: _win32.Handle,
        descriptor: int,
        info: _win32.FileInfo,
    ) -> None:
        """Take ownership of an already opened source handle and descriptor."""
        self._path = path
        self._handle = handle
        self._descriptor = descriptor
        self._info = info
        self._worker = _LocalWorker("syncope-local-source")
        self._closed = False

    @property
    def path(self) -> PureWindowsPath:
        """Lexical path used to open the source."""
        return self._path

    @property
    def size(self) -> int:
        """Size observed when the handle was opened."""
        return self._info.size

    @property
    def modified_at(self) -> datetime:
        """Modification time observed when the handle was opened."""
        return self._info.modified_at

    @classmethod
    def open(cls, path: Path, expected: FilePrecondition) -> LocalSource:
        """Open a regular source file and verify its observed state."""
        pure = _paths.local_path(path)
        chain = _paths.pin_directory(pure.parent)
        try:
            handle, info = _paths.open_regular_file(
                pure,
                access=_win32.FILE_READ_DATA | _win32.FILE_READ_ATTRIBUTES | _win32.SYNCHRONIZE,
                share=_win32.FILE_SHARE_READ,
            )
        finally:
            _win32.close_all_quietly(chain)
        try:
            if not _paths.precondition_matches(info, expected.size, expected.modified_at):
                raise DevicePreconditionError(f"source does not match its observed state: {pure}")
            descriptor = _win32.to_fd(handle, os.O_RDONLY | _O_BINARY)
        except BaseException:
            _win32.close_quietly(handle)
            raise
        return cls(pure, handle, descriptor, info)

    async def read(self, size: int) -> bytes:
        """Read the next chunk from the owned descriptor."""
        return await self._worker.call(os.read, self._descriptor, size)

    async def verify_unchanged(self, expected: FilePrecondition) -> None:
        """Re-check the source handle after the last chunk was read."""
        info = await self._worker.call(_win32.file_info, self._handle)
        if not _paths.precondition_matches(info, expected.size, expected.modified_at):
            raise DevicePreconditionError(f"source changed during transfer: {self._path}")

    async def close(self) -> None:
        """Close the descriptor and wait for the worker before returning."""
        if self._closed:
            return
        self._closed = True
        try:
            await self._worker.call(os.close, self._descriptor)
        finally:
            await self._worker.close()


class LocalTemp:
    """A unique local temporary file that can be published without replacement."""

    def __init__(
        self,
        target: PureWindowsPath,
        temp_path: PureWindowsPath,
        handle: _win32.Handle,
        descriptor: int,
        chain: list[_win32.Handle],
    ) -> None:
        """Take ownership of a checked temporary path, handle and parent chain."""
        self._target = target
        self._temp_path = temp_path
        self._handle = handle
        self._descriptor = descriptor
        self._chain = chain
        self._worker = _LocalWorker("syncope-local-temp")
        self._published = False
        self._closed = False

    @property
    def path(self) -> PureWindowsPath:
        """Absolute path of the owned temporary file."""
        return self._temp_path

    @classmethod
    def create(cls, target: Path) -> LocalTemp:
        """Create a temporary destination beside the final target."""
        pure = _paths.local_path(target)
        chain = _paths.ensure_local_parent(pure)
        temp_path: PureWindowsPath | None = None
        handle: _win32.Handle | None = None
        try:
            if target_exists(pure):
                raise DeviceAlreadyExistsError(f"target already exists: {pure}")
            temp_path, handle = create_temp_file(pure.parent)
            descriptor = _win32.to_fd(handle, os.O_WRONLY | _O_BINARY)
        except BaseException:
            if handle is not None:
                with contextlib.suppress(Exception):
                    _win32.delete_on_close(handle)
                _win32.close_quietly(handle)
            if temp_path is not None:
                delete_quietly(temp_path)
            _win32.close_all_quietly(chain)
            raise
        assert temp_path is not None
        return cls(pure, temp_path, handle, descriptor, chain)

    async def write(self, data: bytes) -> None:
        """Write one chunk to the owned temporary descriptor."""
        await self._worker.call(_write_all, self._descriptor, data)

    async def verify_size(self, expected: int) -> None:
        """Verify the bytes written to the temporary file."""
        info = await self._worker.call(_win32.file_info, self._handle)
        if info.size != expected:
            raise DeviceIOError(f"local temporary size mismatch: {info.size} != {expected}")

    async def set_modified_at(self, modified_at: datetime) -> None:
        """Set the temporary file timestamp before publication."""
        await self._worker.call(_win32.set_file_time, self._handle, modified_at)

    async def modified_at(self) -> datetime:
        """Read back the timestamp of the temporary file."""
        info = await self._worker.call(_win32.file_info, self._handle)
        return info.modified_at

    async def flush(self) -> None:
        """Flush the temporary file to the filesystem."""
        await self._worker.call(_win32.flush, self._handle)

    def _publish_sync(self) -> None:
        """Rename the owned handle and mark the temp as published in the worker."""
        _win32.rename_without_replacing(self._handle, self._target)
        self._published = True

    async def publish(self) -> None:
        """Publish the temporary file without replacing an existing target."""
        await self._worker.call(self._publish_sync)

    @property
    def published(self) -> bool:
        """Whether the temporary file has been renamed to the final target."""
        return self._published

    async def close(self) -> None:
        """Close and, unless published, delete only the owned temporary file."""
        if self._closed:
            return
        self._closed = True
        try:
            if not self._published:
                with contextlib.suppress(Exception):
                    await self._worker.call(_win32.delete_on_close, self._handle)
        finally:
            with contextlib.suppress(BaseException):
                await self._worker.call(os.close, self._descriptor)
            if not self._published:
                with contextlib.suppress(BaseException):
                    await self._worker.call(delete_quietly, self._temp_path)
            _win32.close_all_quietly(self._chain)
            await self._worker.close()


class WindowsLocalBackend:
    """Default Windows implementation of the local side of file transfers."""

    def open_source(self, path: Path, expected: FilePrecondition) -> LocalSource:
        """Open a local regular file and check its observed state."""
        return LocalSource.open(path, expected)

    def prepare_destination(self, path: Path) -> LocalTemp:
        """Create an owned temporary file beside a no-overwrite destination."""
        return LocalTemp.create(path)
