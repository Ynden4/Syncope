"""Shared playlist byte IO, constants and path resolution for Android."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from pathlib import PurePosixPath

from syncope.domain.devices.models import Device
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.errors import PlaylistPublishRejected
from syncope.infra.adb._capabilities import CapabilityProbe
from syncope.infra.adb._client import AdbGateway, RemoteStat
from syncope.infra.adb._paths import (
    AndroidPathMap,
    ensure_parent_chain,
    validate_device_location,
)
from syncope.infra.adb._shell import (
    directory_mode,
    stat_path,
    symlink_mode,
)

MAX_PLAYLIST_BYTES = 4 * 1024 * 1024
_READ_CHUNK = 1024 * 1024
_CLAIM_MTIME = 1_700_000_000


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def _chunks(data: bytes) -> AsyncIterator[bytes]:
    for start in range(0, len(data), _READ_CHUNK):
        yield data[start : start + _READ_CHUNK]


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
