"""Blocking filesystem operations for the Windows device transport."""

from __future__ import annotations

import contextlib
import os
import threading
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from syncope.domain.devices.models import Device
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.infra.fs import _paths, _win32
from syncope.infra.fs.errors import (
    DeviceAlreadyExistsError,
    DeviceConfigurationError,
    DeviceIOError,
    DeviceNotFoundError,
    DeviceOperationCancelledError,
    DevicePreconditionError,
    DeviceRootUnavailableError,
)

_COPY_CHUNK = 1024 * 1024


def _check_stop(stop: threading.Event) -> None:
    if stop.is_set():
        raise DeviceOperationCancelledError("operation cancelled")


def _check_precondition(info: _win32.FileInfo, expected: FilePrecondition, path: PureWindowsPath) -> None:
    if not _paths.precondition_matches(info, expected.size, expected.modified_at):
        raise DevicePreconditionError(f"file does not match its observed state: {path}")


def _target_exists(path: PureWindowsPath) -> bool:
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


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise DeviceIOError("short write to a temporary file")
        view = view[written:]


def _create_temp(parent: PureWindowsPath) -> tuple[PureWindowsPath, _win32.Handle]:
    for _ in range(4):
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


def _delete_quietly(path: PureWindowsPath) -> None:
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


def _copy_file(
    source: _win32.Handle,
    source_info: _win32.FileInfo,
    target: PureWindowsPath,
    stop: threading.Event,
) -> None:
    """Copy an owned source handle to a new target and publish without replacement."""
    source_fd: int | None = None
    temp_fd: int | None = None
    temp_path: PureWindowsPath | None = None
    temp_handle: _win32.Handle | None = None
    published = False
    try:
        _check_stop(stop)
        if _target_exists(target):
            raise DeviceAlreadyExistsError(f"target already exists: {target}")
        temp_path, temp_handle = _create_temp(target.parent)
        source_fd = _win32.to_fd(source, os.O_RDONLY | os.O_BINARY)
        temp_fd = _win32.to_fd(temp_handle, os.O_WRONLY | os.O_BINARY)
        while True:
            _check_stop(stop)
            chunk = os.read(source_fd, _COPY_CHUNK)
            if not chunk:
                break
            _write_all(temp_fd, chunk)
        final_source = _win32.file_info(source)
        if final_source.size != source_info.size or final_source.modified_at != source_info.modified_at:
            raise DevicePreconditionError(f"source changed during copy: {source.path}")
        temp_info = _win32.file_info(temp_handle)
        if temp_info.size != source_info.size:
            raise DeviceIOError(f"copied size does not match the source: {target}")
        _check_stop(stop)
        _win32.set_file_time(temp_handle, source_info.modified_at)
        os.fsync(temp_fd)
        _win32.rename_without_replacing(temp_handle, target)
        published = True
    except OSError as error:
        raise _paths.translate_os_error(error, str(target)) from error
    finally:
        if not published and temp_fd is not None and temp_handle is not None:
            with contextlib.suppress(BaseException):
                _win32.delete_on_close(temp_handle)
        if temp_fd is not None:
            with contextlib.suppress(OSError):
                os.close(temp_fd)
        elif temp_handle is not None:
            _win32.close_quietly(temp_handle)
        if source_fd is not None:
            with contextlib.suppress(OSError):
                os.close(source_fd)
        else:
            _win32.close_quietly(source)
        if temp_path is not None and not published:
            _delete_quietly(temp_path)


def _open_local_source(
    path: PureWindowsPath,
    expected: FilePrecondition,
) -> tuple[_win32.Handle, _win32.FileInfo]:
    chain = _paths.pin_directory(path.parent)
    try:
        source, info = _paths.open_regular_file(
            path,
            access=_win32.FILE_READ_DATA | _win32.FILE_READ_ATTRIBUTES | _win32.SYNCHRONIZE,
            share=_win32.FILE_SHARE_READ,
        )
        try:
            _check_precondition(info, expected, path)
            return source, info
        except BaseException:
            _win32.close_quietly(source)
            raise
    finally:
        _win32.close_all_quietly(chain)


def _open_remote_source(
    device: Device,
    location: DeviceLocation,
    expected: FilePrecondition,
) -> tuple[_win32.Handle, _win32.FileInfo]:
    path = _paths.validate_device_location(device, location)
    handle, info, chain = _paths.open_device_file(
        device,
        path,
        access=_win32.FILE_READ_DATA | _win32.FILE_READ_ATTRIBUTES | _win32.SYNCHRONIZE,
        share=_win32.FILE_SHARE_READ,
    )
    try:
        _check_precondition(info, expected, path)
        return handle, info
    except BaseException:
        _win32.close_quietly(handle)
        raise
    finally:
        _win32.close_all_quietly(chain)


def push(
    device: Device,
    local: Path,
    location: DeviceLocation,
    expected: FilePrecondition,
    stop: threading.Event,
) -> None:
    """Copy a local file into the device without replacing the target."""
    target = _paths.validate_device_location(device, location)
    local_path = _paths.local_path(local)
    source_handle, source_info = _open_local_source(local_path, expected)
    source: _win32.Handle | None = source_handle
    target_chain: list[_win32.Handle] = []
    try:
        _check_stop(stop)
        target_chain = _paths.ensure_target_parent(device, target)
        assert source is not None
        source_for_copy: _win32.Handle = source
        source = None
        _copy_file(source_for_copy, source_info, target, stop)
    finally:
        if source is not None:
            _win32.close_quietly(source)
        _win32.close_all_quietly(target_chain)


def pull(
    device: Device,
    location: DeviceLocation,
    local: Path,
    expected: FilePrecondition,
    stop: threading.Event,
) -> None:
    """Copy a device file to a local path without replacing the target."""
    local_path = _paths.local_path(local)
    source_handle, source_info = _open_remote_source(device, location, expected)
    source: _win32.Handle | None = source_handle
    local_chain: list[_win32.Handle] = []
    try:
        _check_stop(stop)
        local_chain = _paths.ensure_local_parent(local_path)
        assert source is not None
        source_for_copy: _win32.Handle = source
        source = None
        _copy_file(source_for_copy, source_info, local_path, stop)
    finally:
        if source is not None:
            _win32.close_quietly(source)
        _win32.close_all_quietly(local_chain)


def exists(device: Device, location: DeviceLocation) -> bool:
    """Tell whether a regular file exists; a missing parent chain is a true absence."""
    path = _paths.validate_device_location(device, location)
    try:
        handle, _, chain = _paths.open_device_file(
            device,
            path,
            access=_win32.FILE_READ_ATTRIBUTES | _win32.SYNCHRONIZE,
            share=_win32.FILE_SHARE_READ,
        )
    except DeviceNotFoundError as error:
        if isinstance(error, DeviceRootUnavailableError):
            raise
        return False
    _win32.close_quietly(handle)
    _win32.close_all_quietly(chain)
    return True


def read_slice(device: Device, location: DeviceLocation, offset: int, size: int) -> bytes:
    """Read a byte slice from a regular file."""
    if type(offset) is not int or offset < 0:
        raise DeviceConfigurationError("slice offset must be a non-negative integer")
    if type(size) is not int or size < 0:
        raise DeviceConfigurationError("slice size must be a non-negative integer")
    path = _paths.validate_device_location(device, location)
    handle, _, chain = _paths.open_device_file(
        device,
        path,
        access=_win32.FILE_READ_DATA | _win32.FILE_READ_ATTRIBUTES | _win32.SYNCHRONIZE,
        share=_win32.FILE_SHARE_READ,
    )
    fd: int | None = None
    try:
        fd = _win32.to_fd(handle, os.O_RDONLY | os.O_BINARY)
        os.lseek(fd, offset, os.SEEK_SET)
        return os.read(fd, size)
    except OSError as error:
        raise _paths.translate_os_error(error, str(path)) from error
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        else:
            _win32.close_quietly(handle)
        _win32.close_all_quietly(chain)


def remove(
    device: Device,
    location: DeviceLocation,
    expected: FilePrecondition,
    stop: threading.Event,
) -> None:
    """Delete a regular file after verifying its observed state."""
    path = _paths.validate_device_location(device, location)
    handle, info, chain = _paths.open_device_file(
        device,
        path,
        access=_win32.DELETE | _win32.FILE_READ_ATTRIBUTES | _win32.SYNCHRONIZE,
        share=_win32.FILE_SHARE_READ,
    )
    try:
        _check_stop(stop)
        _check_precondition(info, expected, path)
        _win32.delete_on_close(handle)
        handle.close()
    except OSError as error:
        raise _paths.translate_os_error(error, str(path)) from error
    finally:
        _win32.close_quietly(handle)
        _win32.close_all_quietly(chain)
