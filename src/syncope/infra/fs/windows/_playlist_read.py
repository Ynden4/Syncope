"""Checked Windows playlist reads for the publisher."""

from __future__ import annotations

import os
import threading

from syncope.domain.devices.models import Device
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.errors import PlaylistPublishRejected
from syncope.infra.fs.windows import _paths, _win32
from syncope.infra.fs.windows._playlist_files import _O_BINARY, _read_handle, _same_time


def read_playlist_file(
    device: Device,
    location: DeviceLocation,
    expected: FilePrecondition,
    *,
    max_bytes: int,
    stop: threading.Event,
) -> bytes:
    if not location.raw_path.lower().endswith(".m3u8"):
        raise PlaylistPublishRejected("playlist reads are limited to m3u8")
    if stop.is_set():
        raise PlaylistPublishRejected("playlist read was cancelled")
    path = _paths.validate_device_location(device, location)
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
            return _read_handle(descriptor, handle, expected, max_bytes)
        finally:
            os.close(descriptor)
    finally:
        _win32.close_quietly(handle)
        _win32.close_all_quietly(chain)
