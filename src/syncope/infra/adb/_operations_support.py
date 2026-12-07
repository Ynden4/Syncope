"""Shared path, precondition and staging helpers for Android operations."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import PurePosixPath
from uuid import uuid4

from syncope.domain.devices.models import Device
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.infra.adb._capabilities import CapabilityProbe
from syncope.infra.adb._client import MAX_SYNC_PATH, AdbGateway, RemoteStat
from syncope.infra.adb._paths import (
    AndroidPathMap,
    ensure_parent_chain,
    validate_device_location,
)
from syncope.infra.adb._shell import (
    make_directory,
    remove_directory,
    remove_file,
)
from syncope.infra.adb._time import datetime_to_epoch_seconds
from syncope.infra.adb.errors import (
    AdbConfigurationError,
    AdbDeviceError,
    AdbIOError,
    AdbNotAFileError,
    AdbNotFoundError,
    AdbPreconditionError,
    AdbUnsafePathError,
)
from syncope.infra.fs.windows.local import LocalSource

_CHUNK = 64 * 1024


async def _resolve(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    location: DeviceLocation,
    probe: CapabilityProbe,
) -> tuple[PurePosixPath, PurePosixPath, PurePosixPath]:
    """Validate a location and resolve its configured and physical paths."""
    configured = validate_device_location(device, location)
    await probe.base()
    mapping = await path_map.ensure(gateway, require_all=False)
    physical_root = path_map.physical_root(configured, mapping)
    physical = path_map.physical(configured, mapping)
    if len(str(physical).encode("utf-8", "surrogateescape")) > MAX_SYNC_PATH:
        raise AdbConfigurationError(f"ADB sync path is limited to {MAX_SYNC_PATH} bytes: {configured}")
    return configured, physical_root, physical


def _check_remote_precondition(observed: RemoteStat | None, expected: FilePrecondition, path: str) -> None:
    """Require the remote file to still match the caller's observation."""
    if observed is None:
        raise AdbNotFoundError(f"path does not exist: {path}")
    expected_seconds = datetime_to_epoch_seconds(expected.modified_at)
    if observed.size != expected.size or observed.mtime != expected_seconds:
        raise AdbPreconditionError(f"remote file does not match its observed state: {path}")


async def _regular_leaf(
    gateway: AdbGateway,
    physical_root: PurePosixPath,
    physical: PurePosixPath,
    *,
    create_parent: bool = False,
) -> RemoteStat:
    """Check the parent chain and require a regular, non-link leaf."""
    await ensure_parent_chain(gateway, physical_root, physical, create=create_parent)
    observed = await gateway.stat(str(physical))
    if observed is None:
        raise AdbNotFoundError(f"path does not exist: {physical}")
    if observed.is_symlink:
        raise AdbUnsafePathError(f"symlink is not allowed: {physical}")
    if not observed.is_regular:
        raise AdbNotAFileError(f"not a regular file: {physical}")
    return observed


async def _create_staging_directory(gateway: AdbGateway, parent: PurePosixPath) -> PurePosixPath:
    """Create a unique operation-owned staging directory beside the target."""
    for _ in range(4):
        candidate = parent / f".syncope-{uuid4().hex}"
        try:
            created = await make_directory(gateway, str(candidate))
        except BaseException:
            with contextlib.suppress(AdbDeviceError):
                await remove_directory(gateway, str(candidate))
            raise
        if created:
            return candidate
        if await gateway.stat(str(candidate)) is None:
            raise AdbIOError(f"could not create a staging directory under {parent}")
    raise AdbIOError(f"could not allocate a unique staging directory under {parent}")


async def _cleanup_staging(gateway: AdbGateway, directory: PurePosixPath, payload: PurePosixPath) -> None:
    """Best-effort removal of the exact staging objects owned by one upload."""
    with contextlib.suppress(AdbDeviceError):
        await remove_file(gateway, str(payload))
    with contextlib.suppress(AdbDeviceError):
        await remove_directory(gateway, str(directory))


async def _source_chunks(source: LocalSource) -> AsyncIterator[bytes]:
    """Yield bounded local source chunks until EOF."""
    while True:
        chunk = await source.read(_CHUNK)
        if not chunk:
            return
        yield chunk
