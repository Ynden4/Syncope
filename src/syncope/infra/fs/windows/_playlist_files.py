"""Checked Windows playlist file reads and parent-chain verification."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import PureWindowsPath

from syncope.domain.devices.models import Device
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.playlists.errors import PlaylistPublishRejected, PlaylistPublishUncertain
from syncope.infra.fs.windows import _paths, _win32

_O_BINARY = int(getattr(os, "O_BINARY", 0))
_READ_CHUNK = 1024 * 1024


def _same_time(left: datetime, right: datetime) -> bool:
    """Compare Win32 FILETIME and Python stat timestamps within one microsecond."""
    return abs((left - right).total_seconds()) <= 0.000001


def _read_handle(descriptor: int, handle: _win32.Handle, expected: FilePrecondition, max_bytes: int) -> bytes:
    """Read exactly the observed size from an open checked handle."""
    before = _win32.file_info(handle)
    if before.size != expected.size or not _same_time(before.modified_at, expected.modified_at):
        raise PlaylistPublishRejected("playlist no longer matches its precondition")
    if expected.size > max_bytes:
        raise PlaylistPublishRejected("playlist exceeds the read limit")
    os.lseek(descriptor, 0, os.SEEK_SET)
    chunks: list[bytes] = []
    remaining = expected.size
    while remaining > 0:
        chunk = os.read(descriptor, min(_READ_CHUNK, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    after = _win32.file_info(handle)
    if after.size != expected.size or not _same_time(after.modified_at, expected.modified_at):
        raise PlaylistPublishRejected("playlist changed while it was being read")
    data = b"".join(chunks)
    if len(data) != expected.size:
        raise PlaylistPublishRejected("playlist size changed during reading")
    return data


def _verify_chain(chain: list[_win32.Handle], parent: PureWindowsPath) -> None:
    """Require the pinned parent chain to still resolve to the same directory."""
    if not chain:
        raise PlaylistPublishUncertain("pinned playlist parent chain is empty")
    for handle in chain:
        info = _win32.file_info(handle)
        if info.is_reparse_point or not info.is_directory:
            raise PlaylistPublishUncertain("pinned playlist parent chain changed")
    actual = _win32.final_path(chain[-1])
    if _win32.comparable_path(actual) != _win32.comparable_path(parent):
        raise PlaylistPublishUncertain("pinned playlist parent chain no longer matches the target")


def _read_checked(
    device: Device,
    path: PureWindowsPath,
    expected: FilePrecondition,
    max_bytes: int,
) -> tuple[tuple[int, int], bytes]:
    """Read one checked path and return its identity and exact bytes."""
    handle, info, chain = _paths.open_device_file(
        device,
        path,
        access=_win32.FILE_READ_DATA | _win32.FILE_READ_ATTRIBUTES | _win32.SYNCHRONIZE,
        share=_win32.FILE_SHARE_READ,
    )
    try:
        if info.size != expected.size or not _same_time(info.modified_at, expected.modified_at):
            raise PlaylistPublishRejected("playlist no longer matches its precondition")
        descriptor = _win32.to_fd(handle, os.O_RDONLY | _O_BINARY)
        handle.closed = True
        try:
            data = _read_handle(descriptor, handle, expected, max_bytes)
        finally:
            os.close(descriptor)
        return info.identity, data
    finally:
        _win32.close_quietly(handle)
        _win32.close_all_quietly(chain)
