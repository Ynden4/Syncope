"""Minimal lazy Win32 bindings for the Windows filesystem adapter.

The module imports on every platform. Actual bindings are loaded only when a
Windows operation is executed, so domain and mock tests can run on Linux.
"""

from __future__ import annotations

import contextlib
import ctypes
import importlib
import sys
from ctypes import wintypes
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import PureWindowsPath
from typing import Any, Final, cast

from syncope.infra.fs.errors import UnsupportedPlatformError

DELETE: Final = 0x00010000
FILE_READ_DATA: Final = 0x00000001
FILE_WRITE_DATA: Final = 0x00000002
FILE_READ_ATTRIBUTES: Final = 0x00000080
FILE_WRITE_ATTRIBUTES: Final = 0x00000100
SYNCHRONIZE: Final = 0x00100000
FILE_SHARE_READ: Final = 0x00000001
FILE_SHARE_WRITE: Final = 0x00000002
FILE_SHARE_DELETE: Final = 0x00000004
CREATE_NEW: Final = 1
OPEN_EXISTING: Final = 3
FILE_ATTRIBUTE_DIRECTORY: Final = 0x00000010
FILE_ATTRIBUTE_REPARSE_POINT: Final = 0x00000400
FILE_ATTRIBUTE_NORMAL: Final = 0x00000080
FILE_FLAG_BACKUP_SEMANTICS: Final = 0x02000000
FILE_FLAG_OPEN_REPARSE_POINT: Final = 0x00200000
FILE_DISPOSITION_INFO_CLASS: Final = 4
FILE_RENAME_INFO_CLASS: Final = 3
FILE_NAME_NORMALIZED: Final = 0
ERROR_FILE_NOT_FOUND: Final = 2
ERROR_PATH_NOT_FOUND: Final = 3
ERROR_ACCESS_DENIED: Final = 5
ERROR_ALREADY_EXISTS: Final = 183
ERROR_FILE_EXISTS: Final = 80
FILE_TYPE_DISK: Final = 1
DRIVE_UNKNOWN: Final = 0
DRIVE_REMOTE: Final = 4

INVALID_HANDLE_VALUE: Final = ctypes.c_void_p(-1).value
_FILETIME_EPOCH: Final = datetime(1601, 1, 1, tzinfo=UTC)


class FILETIME(ctypes.Structure):
    """Win32 FILETIME structure."""

    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):  # noqa: N801
    """Win32 BY_HANDLE_FILE_INFORMATION structure."""

    _fields_ = [
        ("dwFileAttributes", wintypes.DWORD),
        ("ftCreationTime", FILETIME),
        ("ftLastAccessTime", FILETIME),
        ("ftLastWriteTime", FILETIME),
        ("dwVolumeSerialNumber", wintypes.DWORD),
        ("nFileSizeHigh", wintypes.DWORD),
        ("nFileSizeLow", wintypes.DWORD),
        ("nNumberOfLinks", wintypes.DWORD),
        ("nFileIndexHigh", wintypes.DWORD),
        ("nFileIndexLow", wintypes.DWORD),
    ]


class FILE_DISPOSITION_INFO(ctypes.Structure):  # noqa: N801
    """Win32 FILE_DISPOSITION_INFO structure."""

    _fields_ = [("DeleteFile", ctypes.c_ubyte)]


class FILE_RENAME_INFO(ctypes.Structure):  # noqa: N801
    """Header of the variable-length Win32 FILE_RENAME_INFO structure."""

    _fields_ = [
        ("ReplaceIfExists", ctypes.c_ubyte),
        ("RootDirectory", wintypes.HANDLE),
        ("FileNameLength", wintypes.DWORD),
        ("FileName", ctypes.c_wchar * 1),
    ]


@dataclass(frozen=True, slots=True)
class FileInfo:
    """Facts read from an open handle."""

    attributes: int
    size: int
    modified_at: datetime
    volume_serial: int
    file_index: int

    @property
    def is_directory(self) -> bool:
        """Whether the handle refers to a directory."""
        return bool(self.attributes & FILE_ATTRIBUTE_DIRECTORY)

    @property
    def is_reparse_point(self) -> bool:
        """Whether the handle refers to a symlink, junction or another reparse point."""
        return bool(self.attributes & FILE_ATTRIBUTE_REPARSE_POINT)

    @property
    def identity(self) -> tuple[int, int]:
        """Volume and file index identifying the opened object."""
        return self.volume_serial, self.file_index


_kernel32: Any = None
_IS_WINDOWS = sys.platform == "win32"


def _load_api() -> Any:
    global _kernel32
    if _kernel32 is not None:
        return _kernel32
    if not _IS_WINDOWS:
        raise UnsupportedPlatformError("Win32 filesystem API is only available on Windows")
    factory = getattr(ctypes, "WinDLL")  # noqa: B009
    api = factory("kernel32", use_last_error=True)
    _configure(api)
    _kernel32 = api
    return api


def ensure_available() -> None:
    """Load the Win32 API or raise an explicit platform error."""
    _load_api()


def _configure(api: Any) -> None:
    api.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    api.CreateFileW.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL
    api.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(BY_HANDLE_FILE_INFORMATION)]
    api.GetFileInformationByHandle.restype = wintypes.BOOL
    api.GetFileType.argtypes = [wintypes.HANDLE]
    api.GetFileType.restype = wintypes.DWORD
    api.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    api.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    api.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    api.SetFileInformationByHandle.restype = wintypes.BOOL
    api.SetFileTime.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
    ]
    api.SetFileTime.restype = wintypes.BOOL
    api.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    api.FlushFileBuffers.restype = wintypes.BOOL
    api.CreateDirectoryW.argtypes = [wintypes.LPCWSTR, wintypes.LPVOID]
    api.CreateDirectoryW.restype = wintypes.BOOL


def _win_error(path: str, operation: str) -> OSError:
    get_last_error = getattr(ctypes, "get_last_error")  # noqa: B009
    win_error = getattr(ctypes, "WinError")  # noqa: B009
    error = cast(OSError, win_error(get_last_error()))
    error.filename = path
    error.add_note(operation)
    return error


def _extended_path(path: str | PureWindowsPath) -> str:
    pure = PureWindowsPath(path)
    text = str(pure)
    if text.startswith("\\\\?\\"):
        return text
    if pure.drive.startswith("\\\\"):
        share = pure.drive.lstrip("\\")
        rest = text[len(pure.drive) :].lstrip("\\")
        suffix = f"\\{rest}" if rest else ""
        return f"\\\\?\\UNC\\{share}{suffix}"
    return f"\\\\?\\{text}"


def comparable_path(path: str | PureWindowsPath) -> str:
    """Normalize a Win32 path for case-insensitive, prefix-free comparison."""
    text = str(PureWindowsPath(path))
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    if text.endswith("\\") and not (len(text) == 3 and text[1] == ":"):
        text = text.rstrip("\\")
    return text.casefold()


@dataclass(slots=True)
class Handle:
    """Owned Win32 handle."""

    value: int
    path: str
    closed: bool = False

    def close(self) -> None:
        """Close the handle once."""
        if self.closed:
            return
        self.closed = True
        api = _load_api()
        if not api.CloseHandle(self.value):
            raise _win_error(self.path, "CloseHandle")

    def __enter__(self) -> Handle:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()


def close_quietly(handle: Handle | None) -> None:
    """Close a handle while ignoring close errors during cleanup."""
    if handle is None:
        return
    with contextlib.suppress(OSError):
        handle.close()


def close_all_quietly(handles: list[Handle]) -> None:
    """Close a list of handles in reverse order, ignoring close errors."""
    for handle in reversed(handles):
        close_quietly(handle)


def open_path(
    path: str | PureWindowsPath,
    access: int,
    share: int,
    disposition: int,
    flags: int,
) -> Handle:
    """Open a path with the requested Win32 access, sharing and flags."""
    api = _load_api()
    raw = _extended_path(path)
    handle = api.CreateFileW(raw, access, share, None, disposition, flags, None)
    if handle in (None, INVALID_HANDLE_VALUE):
        raise _win_error(str(path), "CreateFile")
    return Handle(value=int(handle), path=str(path))


def final_path(handle: Handle) -> str:
    """Return the final DOS path of an open handle."""
    api = _load_api()
    size = 512
    while True:
        buffer = ctypes.create_unicode_buffer(size)
        length = api.GetFinalPathNameByHandleW(handle.value, buffer, size, FILE_NAME_NORMALIZED)
        if length == 0:
            raise _win_error(handle.path, "GetFinalPathNameByHandle")
        if length < size:
            return buffer.value
        size = length + 1


def file_info(handle: Handle) -> FileInfo:
    """Read facts and identity from an open handle."""
    api = _load_api()
    info = BY_HANDLE_FILE_INFORMATION()
    if not api.GetFileInformationByHandle(handle.value, ctypes.byref(info)):
        raise _win_error(handle.path, "GetFileInformationByHandle")
    size = (info.nFileSizeHigh << 32) | info.nFileSizeLow
    index = (info.nFileIndexHigh << 32) | info.nFileIndexLow
    return FileInfo(
        attributes=int(info.dwFileAttributes),
        size=size,
        modified_at=filetime_to_datetime(info.ftLastWriteTime),
        volume_serial=int(info.dwVolumeSerialNumber),
        file_index=index,
    )


def file_type(handle: Handle) -> int:
    """Return the Win32 file type of an open handle."""
    api = _load_api()
    result = int(api.GetFileType(handle.value))
    if result == 0:
        raise _win_error(handle.path, "GetFileType")
    return result


def drive_type(path: str | PureWindowsPath) -> int:
    """Return the Win32 drive type of a local path's anchor."""
    pure = PureWindowsPath(path)
    drive = pure.drive
    if not drive or drive.startswith("\\\\"):
        return DRIVE_UNKNOWN
    api = _load_api()
    method = getattr(api, "GetDriveTypeW", None)
    if method is None:
        return DRIVE_UNKNOWN
    method.argtypes = [wintypes.LPCWSTR]
    method.restype = wintypes.UINT
    return int(method(drive))


def filetime_to_datetime(value: FILETIME) -> datetime:
    """Convert a Win32 FILETIME to an aware UTC datetime with microsecond precision."""
    ticks = (value.dwHighDateTime << 32) | value.dwLowDateTime
    return _FILETIME_EPOCH + timedelta(microseconds=ticks // 10)


def datetime_to_filetime(value: datetime) -> FILETIME:
    """Convert an aware datetime to a Win32 FILETIME."""
    delta = value.astimezone(UTC) - _FILETIME_EPOCH
    ticks = ((delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds) * 10
    return FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)


def set_file_time(handle: Handle, modified_at: datetime) -> None:
    """Set the last-write timestamp of an open file."""
    api = _load_api()
    value = datetime_to_filetime(modified_at)
    if not api.SetFileTime(handle.value, None, None, ctypes.byref(value)):
        raise _win_error(handle.path, "SetFileTime")


def flush(handle: Handle) -> None:
    """Flush buffered data of an open file to the filesystem."""
    api = _load_api()
    if not api.FlushFileBuffers(handle.value):
        raise _win_error(handle.path, "FlushFileBuffers")


def create_directory(path: str | PureWindowsPath) -> None:
    """Create one directory; the parent must already exist."""
    api = _load_api()
    if not api.CreateDirectoryW(_extended_path(path), None):
        raise _win_error(str(path), "CreateDirectory")


def delete_on_close(handle: Handle) -> None:
    """Mark an open file for deletion when its last handle is closed."""
    api = _load_api()
    info = FILE_DISPOSITION_INFO(DeleteFile=1)
    if not api.SetFileInformationByHandle(
        handle.value,
        FILE_DISPOSITION_INFO_CLASS,
        ctypes.byref(info),
        ctypes.sizeof(info),
    ):
        raise _win_error(handle.path, "SetFileInformationByHandle(FileDispositionInfo)")


def rename_without_replacing(handle: Handle, target: str | PureWindowsPath) -> None:
    """Rename an open file to a new path, refusing to replace an existing target."""
    api = _load_api()
    encoded = _extended_path(target).encode("utf-16-le")
    buffer_size = ctypes.sizeof(FILE_RENAME_INFO) + len(encoded)
    buffer = ctypes.create_string_buffer(buffer_size)
    info = ctypes.cast(buffer, ctypes.POINTER(FILE_RENAME_INFO)).contents
    info.ReplaceIfExists = 0
    info.RootDirectory = 0
    info.FileNameLength = len(encoded)
    ctypes.memmove(ctypes.addressof(buffer) + FILE_RENAME_INFO.FileName.offset, encoded, len(encoded))
    if not api.SetFileInformationByHandle(handle.value, FILE_RENAME_INFO_CLASS, buffer, buffer_size):
        raise _win_error(str(target), "SetFileInformationByHandle(FileRenameInfo)")


def rename_replacing(handle: Handle, target: str | PureWindowsPath) -> None:
    """Rename an open file over an existing target with ReplaceIfExists=1."""
    api = _load_api()
    encoded = _extended_path(target).encode("utf-16-le")
    buffer_size = ctypes.sizeof(FILE_RENAME_INFO) + len(encoded)
    buffer = ctypes.create_string_buffer(buffer_size)
    info = ctypes.cast(buffer, ctypes.POINTER(FILE_RENAME_INFO)).contents
    info.ReplaceIfExists = 1
    info.RootDirectory = 0
    info.FileNameLength = len(encoded)
    ctypes.memmove(ctypes.addressof(buffer) + FILE_RENAME_INFO.FileName.offset, encoded, len(encoded))
    if not api.SetFileInformationByHandle(handle.value, FILE_RENAME_INFO_CLASS, buffer, buffer_size):
        raise _win_error(str(target), "SetFileInformationByHandle(FileRenameInfo)")


def to_fd(handle: Handle, flags: int) -> int:
    """Transfer an open handle to a CRT file descriptor."""
    module = importlib.import_module("msvcrt")
    opener = getattr(module, "open_osfhandle")  # noqa: B009
    return cast(int, opener(handle.value, flags))
