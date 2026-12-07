"""Guarded Android playlist replacement with a proven exact rename.

This module keeps the public publisher surface; operations and probes are split
into internal modules.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager

from syncope.domain.devices.models import Device
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.publish import PlaylistReplaceRequest
from syncope.infra.adb._capabilities import CapabilityProbe
from syncope.infra.adb._client import AdbGateway
from syncope.infra.adb._paths import AndroidPathMap
from syncope.infra.adb._playlist_create_ops import create_playlist
from syncope.infra.adb._playlist_io import MAX_PLAYLIST_BYTES
from syncope.infra.adb._playlist_probes import create_supported, replace_supported
from syncope.infra.adb._playlist_rename import rename_toybox, rename_without_copy
from syncope.infra.adb._playlist_replace_ops import read_playlist, replace_playlist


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

    async def supports_create(self, location: DeviceLocation) -> bool:
        async with self._locked():
            return await create_supported(self._gateway, self._device, self._path_map, self._probe, location)

    async def create(self, target: DeviceLocation, content: bytes) -> None:
        async with self._locked():
            await create_playlist(self._gateway, self._device, self._path_map, self._probe, target, content)


__all__ = [
    "MAX_PLAYLIST_BYTES",
    "AdbPlaylistPublisher",
    "create_playlist",
    "create_supported",
    "read_playlist",
    "rename_toybox",
    "rename_without_copy",
    "replace_playlist",
    "replace_supported",
]
