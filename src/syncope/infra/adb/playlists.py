"""Android playlist reader: one precondition-checked pull into private staging.

The file is never downloaded when the snapshot size already exceeds the fixed
playlist limit. The staging path is unique, outside every managed root, and is
removed in `finally`; the private run directory is removed when the reader is
closed. A lost ADB transport session fails the task instead of becoming a
per-file diagnostic.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

from syncope.application.playlists.errors import (
    PlaylistReadError,
    PlaylistSourceChangedError,
    PlaylistTooLargeError,
    PlaylistTransportError,
)
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.infra.adb.errors import (
    AdbDeviceError,
    AdbOperationCancelledError,
    AdbPreconditionError,
    AdbTransportError,
)
from syncope.infra.cache.workspace import PLAYLIST_RUN_PREFIX, CatalogWorkspace


class AndroidPlaylistFileReader:
    """Per-scan reader that pulls one playlist file into `paths.tmp`."""

    def __init__(
        self,
        device: BaseDevice,
        *,
        tmp_root: Path,
        max_cache_bytes: int,
    ) -> None:
        if type(max_cache_bytes) is not int or max_cache_bytes <= 0:
            raise ValueError("max_cache_bytes must be a positive integer")
        self._device = device
        self._workspace = CatalogWorkspace(
            tmp_root,
            max_cache_bytes=max_cache_bytes,
            prefix=PLAYLIST_RUN_PREFIX,
        )
        self._started = False
        self._closed = False

    def _ensure_started(self) -> None:
        if not self._started:
            self._workspace.start()
            self._started = True

    async def read(
        self,
        location: DeviceLocation,
        expected: FilePrecondition,
        *,
        max_bytes: int,
    ) -> bytes:
        """Pull one file exactly once and return its verified bytes."""
        if expected.size > max_bytes:
            raise PlaylistTooLargeError(f"playlist exceeds the {max_bytes}-byte limit")
        self._ensure_started()
        staging = self._workspace.new_staging_path(location.raw_path)
        await self._workspace.reserve(expected.size)
        try:
            await self._pull(location, staging, expected)
            try:
                return await asyncio.to_thread(self._read_local, staging, expected.size, max_bytes)
            except OSError as exc:
                raise PlaylistReadError(f"cannot read the temporary playlist ({type(exc).__name__})") from exc
        finally:
            self._workspace.discard(staging)
            with contextlib.suppress(asyncio.CancelledError):
                await self._workspace.release(expected.size)

    async def _pull(self, location: DeviceLocation, staging: Path, expected: FilePrecondition) -> None:
        try:
            await self._device.pull(location, staging, expected=expected)
        except AdbOperationCancelledError:
            raise
        except AdbTransportError as exc:
            raise PlaylistTransportError(str(exc)) from exc
        except AdbPreconditionError as exc:
            raise PlaylistSourceChangedError(str(exc)) from exc
        except AdbDeviceError as exc:
            raise PlaylistReadError(str(exc)) from exc

    @staticmethod
    def _read_local(path: Path, expected_size: int, max_bytes: int) -> bytes:
        actual = path.stat().st_size
        if actual != expected_size:
            raise PlaylistSourceChangedError(f"temporary playlist size changed: {actual} != {expected_size}")
        if actual > max_bytes:
            raise PlaylistTooLargeError(f"playlist exceeds the {max_bytes}-byte limit")
        return path.read_bytes()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await asyncio.to_thread(self._workspace.close)


__all__ = ["AndroidPlaylistFileReader"]
