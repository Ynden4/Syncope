"""Local Windows atomic playlist replacement.

The target is opened through the same checked-handle and pinned-directory-chain
rules as the reader. Original bytes and exact facts are verified from that
handle, the replacement is staged in an exclusively created same-directory
file, and ``SetFileInformationByHandle(FileRenameInfo)`` is invoked with
``ReplaceIfExists=1``. There is no copy, truncate, delete or rename fallback.

The only window is between the final target check and the rename; it is bounded
by the pinned parent chain and documented in ADR-0031.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import stat
import threading
import uuid
from datetime import datetime
from pathlib import Path, PureWindowsPath

from syncope.domain.devices.models import Device, DeviceKind
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.errors import PlaylistPublishRejected, PlaylistPublishUncertain
from syncope.domain.playlists.paths import validate_playlist_location
from syncope.domain.playlists.publish import PlaylistReplaceRequest
from syncope.exceptions import DomainError
from syncope.infra.fs._runtime import run_blocking
from syncope.infra.fs.errors import DeviceNotFoundError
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
        if not location.raw_path.lower().endswith(".m3u8"):
            raise PlaylistPublishRejected("playlist reads are limited to m3u8")
        if stop.is_set():
            raise PlaylistPublishRejected("playlist read was cancelled")
        path = _paths.validate_device_location(self._device, location)
        handle, info, chain = _paths.open_device_file(
            self._device,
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
        if self._device.kind is not DeviceKind.WINDOWS:
            raise PlaylistPublishRejected("local publisher supports Windows playlists only")
        if not location.raw_path.lower().endswith(".m3u8"):
            raise PlaylistPublishRejected("playlist creation is limited to m3u8")
        try:
            validate_playlist_location(self._device, location)
        except DomainError as exc:
            raise PlaylistPublishRejected(str(exc)) from exc
        target = _paths.validate_device_location(self._device, location)
        if location.raw_path.startswith("\\\\"):
            raise PlaylistPublishRejected("playlist path is not a supported local volume path")
        if _win32.drive_type(target) in (_win32.DRIVE_UNKNOWN, _win32.DRIVE_REMOTE):
            raise PlaylistPublishRejected("playlist path is not on a local filesystem")
        if stop.is_set():
            raise PlaylistPublishRejected("playlist creation was cancelled before mkdir")
        try:
            chain = _paths.ensure_target_parent(self._device, target)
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
                    self._device,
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
            self._verify_created(target, content)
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

    def _verify_created(self, target: PureWindowsPath, content: bytes) -> None:
        try:
            handle, info, chain = _paths.open_device_file(
                self._device,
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

    def _replace(self, request: PlaylistReplaceRequest, stop: threading.Event) -> None:
        if self._device.kind is not DeviceKind.WINDOWS:
            raise PlaylistPublishRejected("local publisher supports Windows playlists only")
        if not request.location.raw_path.lower().endswith(".m3u8"):
            raise PlaylistPublishRejected("playlist replacement is limited to m3u8")
        try:
            validate_playlist_location(self._device, request.location)
        except DomainError as exc:
            raise PlaylistPublishRejected(str(exc)) from exc
        target = _paths.validate_device_location(self._device, request.location)
        if request.location.raw_path.startswith("\\\\"):
            raise PlaylistPublishRejected("playlist path is not a supported local volume path")
        if _win32.drive_type(target) in (_win32.DRIVE_UNKNOWN, _win32.DRIVE_REMOTE):
            raise PlaylistPublishRejected("playlist path is not on a local filesystem")
        try:
            handle, info, chain = _paths.open_device_file(
                self._device,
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
                    self._device,
                    target,
                    request.expected,
                    max(request.expected.size, 1),
                )
            except PlaylistPublishRejected as exc:
                raise PlaylistPublishRejected("playlist changed before replacement") from exc
            if (
                identity_again != original_identity
                or hashlib.sha256(original_again).hexdigest() != request.original_sha256
            ):
                raise PlaylistPublishRejected("playlist identity changed before replacement")
            _verify_chain(chain, target.parent)
            try:
                _win32.rename_replacing(stage_handle, str(target))
            except OSError as exc:
                try:
                    _identity, current = _read_checked(
                        self._device,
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
            self._verify_output(target, request)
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

    def _verify_output(self, target: PureWindowsPath, request: PlaylistReplaceRequest) -> None:
        """Reopen the visible target and require the exact planned bytes."""
        try:
            handle, info, chain = _paths.open_device_file(
                self._device,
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


__all__ = ["WindowsPlaylistPublisher"]
