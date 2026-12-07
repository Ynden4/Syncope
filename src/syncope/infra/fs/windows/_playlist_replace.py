"""Checked Windows playlist replacement for the publisher."""

from __future__ import annotations

import contextlib
import hashlib
import os
import stat
import threading
import uuid
from pathlib import Path, PureWindowsPath

from syncope.domain.devices.models import Device, DeviceKind
from syncope.domain.playlists.errors import PlaylistPublishRejected, PlaylistPublishUncertain
from syncope.domain.playlists.paths import validate_playlist_location
from syncope.domain.playlists.publish import PlaylistReplaceRequest
from syncope.exceptions import DomainError
from syncope.infra.fs.windows import _paths, _win32
from syncope.infra.fs.windows._playlist_files import (
    _O_BINARY,
    _READ_CHUNK,
    _read_checked,
    _read_handle,
    _same_time,
    _verify_chain,
)


def _verify_replaced_playlist(target: PureWindowsPath, request: PlaylistReplaceRequest, device: Device) -> None:
    """Reopen the visible target and require the exact planned bytes."""
    try:
        handle, info, chain = _paths.open_device_file(
            device,
            target,
            access=_win32.FILE_READ_DATA | _win32.FILE_READ_ATTRIBUTES | _win32.SYNCHRONIZE,
            share=_win32.FILE_SHARE_READ,
        )
    except Exception as exc:
        raise PlaylistPublishUncertain(f"published playlist cannot be reopened: {exc}") from exc
    descriptor: int | None = None
    try:
        if info.size != len(request.output):
            raise PlaylistPublishUncertain("published playlist has an unexpected size")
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
        if len(data) != len(request.output) or hashlib.sha256(data).hexdigest() != request.output_sha256:
            raise PlaylistPublishUncertain("published playlist digest does not match the intended output")
    except PlaylistPublishUncertain:
        raise
    except Exception as exc:
        raise PlaylistPublishUncertain(f"published playlist readback failed: {exc}") from exc
    finally:
        if descriptor is not None:
            with contextlib.suppress(OSError):
                os.close(descriptor)
        _win32.close_quietly(handle)
        _win32.close_all_quietly(chain)


def replace_playlist_file(device: Device, request: PlaylistReplaceRequest, stop: threading.Event) -> None:
    if device.kind is not DeviceKind.WINDOWS:
        raise PlaylistPublishRejected("local publisher supports Windows playlists only")
    if not request.location.raw_path.lower().endswith(".m3u8"):
        raise PlaylistPublishRejected("playlist replacement is limited to m3u8")
    try:
        validate_playlist_location(device, request.location)
    except DomainError as exc:
        raise PlaylistPublishRejected(str(exc)) from exc
    target = _paths.validate_device_location(device, request.location)
    if request.location.raw_path.startswith("\\\\"):
        raise PlaylistPublishRejected("playlist path is not a supported local volume path")
    if _win32.drive_type(target) in (_win32.DRIVE_UNKNOWN, _win32.DRIVE_REMOTE):
        raise PlaylistPublishRejected("playlist path is not on a local filesystem")
    try:
        handle, info, chain = _paths.open_device_file(
            device,
            target,
            access=_win32.FILE_READ_DATA | _win32.FILE_READ_ATTRIBUTES | _win32.SYNCHRONIZE,
            share=_win32.FILE_SHARE_READ,
        )
    except Exception as exc:
        raise PlaylistPublishRejected(f"playlist target cannot be checked safely: {exc}") from exc
    descriptor: int | None = None
    stage_path = Path(target.parent) / f".syncope-playlist-{uuid.uuid4().hex}.tmp"
    stage_handle: _win32.Handle | None = None
    stage_descriptor: int | None = None
    stage_owned = False
    replaced = False
    original_identity: tuple[int, int] | None = None
    try:
        if info.size != request.expected.size or not _same_time(info.modified_at, request.expected.modified_at):
            raise PlaylistPublishRejected("playlist no longer matches its precondition")
        original_identity = info.identity
        original_mode = stat.S_IMODE(os.stat(target).st_mode)
        try:
            descriptor = _win32.to_fd(handle, os.O_RDONLY | _O_BINARY)
            handle.closed = True
            original = _read_handle(descriptor, handle, request.expected, max(request.expected.size, 1))
        finally:
            if descriptor is not None:
                os.close(descriptor)
                descriptor = None
        if hashlib.sha256(original).hexdigest() != request.original_sha256:
            raise PlaylistPublishRejected("playlist bytes do not match the sealed original digest")
        if stop.is_set():
            raise PlaylistPublishRejected("playlist replacement was cancelled before staging")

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
        stage_handle.closed = True
        with os.fdopen(stage_descriptor, "wb", closefd=False) as stream:
            stream.write(request.output)
            stream.flush()
            os.fsync(stream.fileno())
        with contextlib.suppress(OSError):
            os.chmod(stage_path, original_mode)
        _win32.flush(stage_handle)
        if stop.is_set():
            raise PlaylistPublishRejected("playlist replacement was cancelled before dispatch")

        try:
            identity_again, original_again = _read_checked(
                device,
                target,
                request.expected,
                max(request.expected.size, 1),
            )
        except PlaylistPublishRejected as exc:
            raise PlaylistPublishRejected("playlist changed before replacement") from exc
        if identity_again != original_identity or hashlib.sha256(original_again).hexdigest() != request.original_sha256:
            raise PlaylistPublishRejected("playlist identity changed before replacement")
        _verify_chain(chain, target.parent)
        try:
            _win32.rename_replacing(stage_handle, str(target))
        except OSError as exc:
            try:
                _identity, current = _read_checked(
                    device,
                    target,
                    request.expected,
                    max(request.expected.size, 1),
                )
                unchanged = hashlib.sha256(current).hexdigest() == request.original_sha256 and stage_path.exists()
            except PlaylistPublishRejected:
                unchanged = False
            if unchanged:
                raise PlaylistPublishRejected(f"playlist replacement was refused: {exc}") from exc
            raise PlaylistPublishUncertain(f"playlist replacement outcome cannot be proven: {exc}") from exc
        replaced = True
        if stage_descriptor is not None:
            os.close(stage_descriptor)
            stage_descriptor = None
        _verify_chain(chain, target.parent)
        _verify_replaced_playlist(target, request, device)
        with contextlib.suppress(OSError):
            directory = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except (PlaylistPublishRejected, PlaylistPublishUncertain):
        raise
    except Exception as exc:
        if replaced:
            raise PlaylistPublishUncertain(f"playlist was replaced but verification failed: {exc}") from exc
        raise PlaylistPublishRejected(f"playlist replacement failed: {exc}") from exc
    finally:
        if stage_descriptor is not None:
            with contextlib.suppress(OSError):
                os.close(stage_descriptor)
        _win32.close_quietly(stage_handle)
        _win32.close_quietly(handle)
        _win32.close_all_quietly(chain)
        if stage_owned and not replaced:
            with contextlib.suppress(OSError):
                stage_path.unlink(missing_ok=True)
