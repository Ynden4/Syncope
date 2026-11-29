"""Guarded Android playlist replacement with a no-copy exact rename.

The adapter never falls back to ``cp``, ``mv -f`` or unlink. A target root is
usable only after an owned-scratch probe proves that
``mv --no-copy -fT -- <stage> <target>`` exists and replaces exactly the staged
destination. Apply then reads the complete bounded original, uploads and
verifies an owned stage in the same parent directory, rechecks the original and
root identity, dispatches one quoted rename, and verifies the real target.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from pathlib import PurePosixPath
from uuid import uuid4

from syncope.domain.devices.models import Device
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.publish import (
    PlaylistPublishRejected,
    PlaylistPublishUncertain,
    PlaylistReplaceRequest,
)
from syncope.infra.adb._capabilities import CapabilityProbe
from syncope.infra.adb._client import AdbGateway, RemoteStat, ShellResult
from syncope.infra.adb._paths import (
    AndroidPathMap,
    ensure_parent_chain,
    validate_device_location,
    verify_root,
)
from syncope.infra.adb._shell import (
    directory_mode,
    make_directory,
    quote,
    remove_directory,
    remove_file,
    stat_path,
    symlink_mode,
)
from syncope.infra.adb._time import datetime_to_epoch_seconds
from syncope.infra.adb.errors import AdbDeviceError, AdbTransportError

MAX_PLAYLIST_BYTES = 4 * 1024 * 1024
_READ_CHUNK = 1024 * 1024


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def _chunks(data: bytes) -> AsyncIterator[bytes]:
    for start in range(0, len(data), _READ_CHUNK):
        yield data[start : start + _READ_CHUNK]


async def rename_without_copy(gateway: AdbGateway, staging: PurePosixPath, target: PurePosixPath) -> ShellResult:
    """Run one fixed GNU-style no-copy exact-destination rename command."""
    command = f"mv --no-copy -fT -- {quote(str(staging))} {quote(str(target))}"
    return await gateway.shell(command)


async def _resolve(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    probe: CapabilityProbe,
    location: DeviceLocation,
) -> tuple[PurePosixPath, PurePosixPath, PurePosixPath]:
    if location.device_id != device.device_id:
        raise PlaylistPublishRejected("playlist belongs to another device")
    if not location.raw_path.lower().endswith(".m3u8"):
        raise PlaylistPublishRejected("Android playlist replacement is limited to m3u8")
    configured = validate_device_location(device, location)
    await probe.base()
    mapping = await path_map.ensure(gateway, require_all=False)
    physical_root = path_map.physical_root(configured, mapping)
    physical = path_map.physical(configured, mapping)
    return configured, physical_root, physical


async def _regular_target(
    gateway: AdbGateway,
    physical_root: PurePosixPath,
    physical: PurePosixPath,
) -> RemoteStat:
    await ensure_parent_chain(gateway, physical_root, physical, create=False)
    observed = await stat_path(gateway, str(physical))
    if observed is None:
        raise PlaylistPublishRejected("playlist target is missing")
    if symlink_mode(observed.mode):
        raise PlaylistPublishRejected("playlist target is a symlink")
    if directory_mode(observed.mode) or symlink_mode(observed.mode) or not observed.is_regular:
        raise PlaylistPublishRejected("playlist target is not a regular file")
    return observed


async def _read_remote(gateway: AdbGateway, path: PurePosixPath, size: int) -> bytes:
    if size > MAX_PLAYLIST_BYTES:
        raise PlaylistPublishRejected("playlist exceeds the bounded read limit")
    chunks: list[bytes] = []
    total = 0
    try:
        async for chunk in gateway.recv(str(path)):
            total += len(chunk)
            if total > size:
                raise PlaylistPublishRejected("playlist grew during read")
            chunks.append(chunk)
    except PlaylistPublishRejected:
        raise
    except Exception as exc:
        raise PlaylistPublishRejected(f"playlist read failed: {exc}") from exc
    data = b"".join(chunks)
    if len(data) != size:
        raise PlaylistPublishRejected("playlist size changed during read")
    return data


async def _probe_rename(gateway: AdbGateway, directory: PurePosixPath) -> bool:
    """Prove the exact rename primitive in an operation-owned scratch directory."""
    probe_dir = directory / f".syncope-playlist-probe-{uuid4().hex}"
    if not await make_directory(gateway, str(probe_dir)):
        return False
    source = probe_dir / "source"
    target = probe_dir / "target"
    try:
        await gateway.send(str(source), _chunks(b"renamed-playlist"), mode=0o600, mtime=1_700_000_000)
        await gateway.send(str(target), _chunks(b"old-playlist"), mode=0o600, mtime=1_700_000_001)
        try:
            result = await rename_without_copy(gateway, source, target)
        except AdbTransportError:
            return False
        if result.status != 0:
            return False
        source_after = await stat_path(gateway, str(source))
        target_after = await stat_path(gateway, str(target))
        if source_after is not None or target_after is None or not target_after.is_regular:
            return False
        if target_after.size != len(b"renamed-playlist") or target_after.mtime != 1_700_000_000:
            return False
        return await _read_remote(gateway, target, target_after.size) == b"renamed-playlist"
    except AdbDeviceError:
        return False
    finally:
        await remove_file(gateway, str(source))
        await remove_file(gateway, str(target))
        await remove_directory(gateway, str(probe_dir))


async def replace_supported(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    probe: CapabilityProbe,
    location: DeviceLocation,
) -> bool:
    """Report whether this exact target root has a verified no-copy rename."""
    try:
        await probe.require_tool("mv")
        configured, physical_root, physical = await _resolve(gateway, device, path_map, probe, location)
        await _regular_target(gateway, physical_root, physical)
        await verify_root(gateway, device, path_map, configured, physical_root)
        return await _probe_rename(gateway, physical.parent)
    except (AdbDeviceError, PlaylistPublishRejected):
        return False


async def read_playlist(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    probe: CapabilityProbe,
    location: DeviceLocation,
    expected: FilePrecondition,
    max_bytes: int,
) -> bytes:
    _configured, physical_root, physical = await _resolve(gateway, device, path_map, probe, location)
    observed = await _regular_target(gateway, physical_root, physical)
    if observed.size != expected.size or observed.mtime != datetime_to_epoch_seconds(expected.modified_at):
        raise PlaylistPublishRejected("playlist no longer matches its precondition")
    if observed.size > max_bytes:
        raise PlaylistPublishRejected("playlist exceeds the read limit")
    return await _read_remote(gateway, physical, observed.size)


async def replace_playlist(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    probe: CapabilityProbe,
    request: PlaylistReplaceRequest,
) -> None:
    configured, physical_root, physical = await _resolve(gateway, device, path_map, probe, request.location)
    await probe.require_tool("mv")
    observed = await _regular_target(gateway, physical_root, physical)
    if observed.size != request.expected.size or observed.mtime != datetime_to_epoch_seconds(
        request.expected.modified_at
    ):
        raise PlaylistPublishRejected("playlist no longer matches its precondition")
    if observed.size > MAX_PLAYLIST_BYTES:
        raise PlaylistPublishRejected("playlist exceeds the bounded read limit")
    original = await _read_remote(gateway, physical, observed.size)
    if _digest(original) != request.original_sha256:
        raise PlaylistPublishRejected("playlist bytes do not match the sealed original digest")
    if not await _probe_rename(gateway, physical.parent):
        raise PlaylistPublishRejected("Android target root has no verified no-copy rename primitive")

    staging_dir = physical.parent / f".syncope-playlist-stage-{uuid4().hex}"
    if not await make_directory(gateway, str(staging_dir)):
        raise PlaylistPublishRejected("cannot create an owned Android playlist staging directory")
    stage = staging_dir / "payload"
    dispatched = False
    try:
        await probe.require_tool("stat")
        await gateway.send(
            str(stage),
            _chunks(request.output),
            mode=0o600,
            mtime=datetime_to_epoch_seconds(request.expected.modified_at),
        )
        staged = await stat_path(gateway, str(stage))
        if staged is None or not staged.is_regular or staged.size != len(request.output):
            raise PlaylistPublishRejected("staged playlist has an unexpected size")
        if await _read_remote(gateway, stage, staged.size) != request.output:
            raise PlaylistPublishRejected("staged playlist readback differs from the intended output")
        current = await stat_path(gateway, str(physical))
        if (
            current is None
            or not current.is_regular
            or current.size != observed.size
            or current.mtime != observed.mtime
        ):
            raise PlaylistPublishRejected("playlist changed before replacement")
        original_again = await _read_remote(gateway, physical, observed.size)
        if _digest(original_again) != request.original_sha256:
            raise PlaylistPublishRejected("playlist changed before replacement")
        await verify_root(gateway, device, path_map, configured, physical_root)
        try:
            dispatched = True
            result = await rename_without_copy(gateway, stage, physical)
        except asyncio.CancelledError:
            raise PlaylistPublishUncertain("playlist rename was cancelled after dispatch") from None
        except AdbTransportError as exc:
            raise PlaylistPublishUncertain("playlist rename transport failed after dispatch") from exc
        final = await stat_path(gateway, str(physical))
        if result.status != 0:
            if (
                final is not None
                and final.is_regular
                and final.size == request.expected.size
                and final.mtime == datetime_to_epoch_seconds(request.expected.modified_at)
            ):
                final_data = await _read_remote(gateway, physical, final.size)
                if _digest(final_data) == request.original_sha256:
                    raise PlaylistPublishRejected("Android playlist rename was refused")
            raise PlaylistPublishUncertain("Android playlist rename returned an unproven status")
        if final is None or not final.is_regular or final.size != len(request.output):
            raise PlaylistPublishUncertain("Android playlist rename did not produce the intended target")
        published = await _read_remote(gateway, physical, final.size)
        if _digest(published) != request.output_sha256:
            raise PlaylistPublishUncertain("Android published playlist digest differs from the intended output")
        await verify_root(gateway, device, path_map, configured, physical_root)
    except (PlaylistPublishRejected, PlaylistPublishUncertain):
        raise
    except Exception as exc:
        if dispatched:
            raise PlaylistPublishUncertain(f"Android playlist replacement could not be verified: {exc}") from exc
        raise PlaylistPublishRejected(f"Android playlist replacement failed before dispatch: {exc}") from exc
    finally:
        await remove_file(gateway, str(stage))
        await remove_directory(gateway, str(staging_dir))


class AdbPlaylistPublisher:
    """Publisher bound to one Android transport and its coordination lock."""

    def __init__(
        self,
        gateway: AdbGateway,
        device: Device,
        path_map: AndroidPathMap,
        probe: CapabilityProbe,
        *,
        coordination: AbstractAsyncContextManager[None] | None = None,
    ) -> None:
        self._gateway = gateway
        self._device = device
        self._path_map = path_map
        self._probe = probe
        self._coordination = coordination

    @contextlib.asynccontextmanager
    async def _locked(self) -> AsyncIterator[None]:
        if self._coordination is None:
            yield
            return
        async with self._coordination:
            yield

    async def supports(self, location: DeviceLocation) -> bool:
        async with self._locked():
            return await replace_supported(self._gateway, self._device, self._path_map, self._probe, location)

    async def read(
        self,
        location: DeviceLocation,
        expected: FilePrecondition,
        *,
        max_bytes: int,
    ) -> bytes:
        async with self._locked():
            return await read_playlist(
                self._gateway,
                self._device,
                self._path_map,
                self._probe,
                location,
                expected,
                max_bytes,
            )

    async def replace(self, request: PlaylistReplaceRequest) -> None:
        async with self._locked():
            await replace_playlist(self._gateway, self._device, self._path_map, self._probe, request)


__all__ = [
    "MAX_PLAYLIST_BYTES",
    "AdbPlaylistPublisher",
    "read_playlist",
    "rename_without_copy",
    "replace_playlist",
    "replace_supported",
]
