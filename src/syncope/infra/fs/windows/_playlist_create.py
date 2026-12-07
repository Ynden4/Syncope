"""Checked Windows playlist creation for the publisher."""

from __future__ import annotations

import contextlib
import os
import threading
import uuid
from pathlib import Path, PureWindowsPath

from syncope.domain.devices.models import Device, DeviceKind
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.errors import PlaylistPublishRejected, PlaylistPublishUncertain
from syncope.domain.playlists.paths import validate_playlist_location
from syncope.exceptions import DomainError
from syncope.infra.fs.errors import DeviceNotFoundError
from syncope.infra.fs.windows import _paths, _win32
from syncope.infra.fs.windows._playlist_files import _O_BINARY, _READ_CHUNK, _verify_chain


def _verify_created_playlist(target: PureWindowsPath, content: bytes, device: Device) -> None:
    try:
        handle, info, chain = _paths.open_device_file(
            device,
            target,
            access=_win32.FILE_READ_DATA | _win32.FILE_READ_ATTRIBUTES | _win32.SYNCHRONIZE,
            share=_win32.FILE_SHARE_READ,
        )
    except Exception as exc:
        raise PlaylistPublishUncertain(f"created playlist cannot be reopened: {exc}") from exc
    descriptor: int | None = None
    try:
        if info.size != len(content):
            raise PlaylistPublishUncertain("created playlist has an unexpected size")
        descriptor = _win32.to_fd(handle, os.O_RDONLY | _O_BINARY)
        handle.closed = True
        os.lseek(descriptor, 0, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = info.size
        while remaining > 0:
            chunk = os.read(descriptor, min(_READ_CHUNK, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if data != content:
            raise PlaylistPublishUncertain("created playlist bytes do not match the intended output")
    except PlaylistPublishUncertain:
        raise
    except Exception as exc:
        raise PlaylistPublishUncertain(f"created playlist readback failed: {exc}") from exc
    finally:
        if descriptor is not None:
            with contextlib.suppress(OSError):
                os.close(descriptor)
        _win32.close_quietly(handle)
        _win32.close_all_quietly(chain)


def create_playlist_file(
    device: Device,
    location: DeviceLocation,
    content: bytes,
    stop: threading.Event,
) -> None:
    if device.kind is not DeviceKind.WINDOWS:
        raise PlaylistPublishRejected("local publisher supports Windows playlists only")
    if not location.raw_path.lower().endswith(".m3u8"):
        raise PlaylistPublishRejected("playlist creation is limited to m3u8")
    try:
        validate_playlist_location(device, location)
    except DomainError as exc:
        raise PlaylistPublishRejected(str(exc)) from exc
    target = _paths.validate_device_location(device, location)
    if location.raw_path.startswith("\\\\"):
        raise PlaylistPublishRejected("playlist path is not a supported local volume path")
    if _win32.drive_type(target) in (_win32.DRIVE_UNKNOWN, _win32.DRIVE_REMOTE):
        raise PlaylistPublishRejected("playlist path is not on a local filesystem")
    if stop.is_set():
        raise PlaylistPublishRejected("playlist creation was cancelled before mkdir")
    try:
        chain = _paths.ensure_target_parent(device, target)
    except Exception as exc:
        raise PlaylistPublishRejected(f"cannot prepare playlist destination: {exc}") from exc
    stage_path = Path(target.parent) / f".syncope-playlist-{uuid.uuid4().hex}.tmp"
    stage_handle: _win32.Handle | None = None
    stage_descriptor: int | None = None
    stage_owned = False
    published = False
    try:
        if stop.is_set():
            raise PlaylistPublishRejected("playlist creation was cancelled before staging")
        try:
            existing_handle, _existing_info, existing_chain = _paths.open_device_file(
                device,
                target,
                access=_win32.FILE_READ_ATTRIBUTES,
                share=_win32.FILE_SHARE_READ | _win32.FILE_SHARE_WRITE,
            )
        except DeviceNotFoundError:
            pass
        except Exception as exc:
            raise PlaylistPublishRejected(f"playlist target is occupied or unsafe: {exc}") from exc
        else:
            _win32.close_quietly(existing_handle)
            _win32.close_all_quietly(existing_chain)
            raise PlaylistPublishRejected("playlist target already exists")

        try:
            stage_handle = _win32.open_path(
                PureWindowsPath(stage_path),
                _win32.DELETE
                | _win32.FILE_WRITE_DATA
                | _win32.FILE_READ_ATTRIBUTES
                | _win32.FILE_READ_DATA
                | _win32.SYNCHRONIZE,
                0,
                _win32.CREATE_NEW,
                _win32.FILE_ATTRIBUTE_NORMAL,
            )
        except OSError as exc:
            raise PlaylistPublishRejected(f"cannot create playlist staging file: {exc}") from exc
        stage_owned = True
        stage_descriptor = _win32.to_fd(stage_handle, os.O_WRONLY | _O_BINARY)
        with os.fdopen(stage_descriptor, "wb", closefd=False) as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        _win32.flush(stage_handle)
        if stop.is_set():
            raise PlaylistPublishRejected("playlist creation was cancelled before dispatch")
        _verify_chain(chain, target.parent)
        try:
            _win32.rename_without_replacing(stage_handle, str(target))
        except OSError as exc:
            if Path(target).exists() and Path(stage_path).exists():
                raise PlaylistPublishRejected("playlist target was occupied before publication") from exc
            raise PlaylistPublishUncertain(f"playlist creation outcome cannot be proven: {exc}") from exc
        published = True
        if stage_descriptor is not None:
            os.close(stage_descriptor)
            stage_descriptor = None
        _verify_chain(chain, target.parent)
        _verify_created_playlist(target, content, device)
    except (PlaylistPublishRejected, PlaylistPublishUncertain):
        raise
    except Exception as exc:
        if published:
            raise PlaylistPublishUncertain(f"playlist was created but verification failed: {exc}") from exc
        raise PlaylistPublishRejected(f"playlist creation failed: {exc}") from exc
    finally:
        if stage_descriptor is not None:
            with contextlib.suppress(OSError):
                os.close(stage_descriptor)
        _win32.close_quietly(stage_handle)
        _win32.close_all_quietly(chain)
        if stage_owned and not published:
            with contextlib.suppress(OSError):
                stage_path.unlink(missing_ok=True)
