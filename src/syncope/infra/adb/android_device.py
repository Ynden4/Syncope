"""Android device transport implementing the full ``BaseDevice`` contract."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from syncope.application.playlists.sync.models import PlaylistReplaceRequest
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot, device_path
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.devices.scan import FilePrecondition, ScanProgressCallback, ScanResult
from syncope.domain.paths.models import CanonicalPath, DeviceLocation
from syncope.domain.snapshots.models import (
    DeviceSnapshot,
    SnapshotResult,
    SnapshotScopeKind,
    TrackSnapshot,
)
from syncope.infra.adb import _flat_evidence, _operations
from syncope.infra.adb._capabilities import CapabilityProbe
from syncope.infra.adb._client import AdbGateway, AsyncAdbGateway
from syncope.infra.adb._paths import (
    AndroidPathMap,
    all_scan_roots,
    canonical_paths,
    path_sort_key,
    relevant_exclusions,
    validate_device_location,
)
from syncope.infra.adb._scan import (
    FileFact,
    build_jobs,
    observe_locations,
    scan_jobs,
)
from syncope.infra.adb.errors import (
    AdbConfigurationError,
    AdbUnsupportedDeviceKindError,
)
from syncope.infra.fs.windows.local import WindowsLocalBackend


class AndroidDevice(BaseDevice):
    """ADB-backed storage node with explicit root mappings and Android safety.

    The constructor performs no network I/O. The first operation resolves the
    configured roots through the device, records their physical paths and
    verifies the capabilities required by that operation. A later alias change
    is an error: callers must create a new adapter instead of silently writing
    through a different physical folder.
    """

    def __init__(
        self,
        device: Device,
        *,
        serial: str,
        host: str = "127.0.0.1",
        port: int = 5037,
        connect_timeout: float = 10.0,
        read_timeout: float = 60.0,
        write_timeout: float = 60.0,
        scan_workers: int = 4,
        progress_interval: float = 0.1,
        max_connections: int = 4,
        gateway: AdbGateway | None = None,
        local_backend: _operations.LocalFileBackend | None = None,
    ) -> None:
        """Bind the adapter to an Android descriptor and explicit ADB serial.

        Args:
            device: Device descriptor; ``kind`` must be ``DeviceKind.ANDROID``.
            serial: ADB transport serial or wireless transport identifier.
            host: ADB server host.
            port: ADB server port.
            connect_timeout: Socket connect timeout in seconds.
            read_timeout: Per-frame read timeout in seconds.
            write_timeout: Per-frame write timeout in seconds.
            scan_workers: Maximum concurrent directory listings per scan job.
            progress_interval: Minimum delay between coalesced progress callbacks.
            max_connections: Maximum concurrent ADB shell/sync sessions.
            gateway: Optional pre-built gateway, primarily for tests.
            local_backend: Optional local transfer backend, primarily for tests.

        Raises:
            AdbUnsupportedDeviceKindError: The descriptor is not Android.
            AdbConfigurationError: A constructor parameter is invalid.

        """
        if device.kind is not DeviceKind.ANDROID:
            raise AdbUnsupportedDeviceKindError("AndroidDevice requires an Android device descriptor")
        if not isinstance(serial, str) or not serial.strip():
            raise AdbConfigurationError("ADB serial must be a non-empty string")
        if not isinstance(host, str) or not host.strip():
            raise AdbConfigurationError("ADB host must be a non-empty string")
        if type(port) is not int or not 1 <= port <= 65535:
            raise AdbConfigurationError("ADB port must be an integer in 1..65535")
        for name, value in (
            ("connect_timeout", connect_timeout),
            ("read_timeout", read_timeout),
            ("write_timeout", write_timeout),
            ("progress_interval", progress_interval),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise AdbConfigurationError(f"{name} must be a positive finite number")
        if type(scan_workers) is not int or scan_workers < 1:
            raise AdbConfigurationError("scan_workers must be a positive integer")
        if type(max_connections) is not int or max_connections < 1:
            raise AdbConfigurationError("max_connections must be a positive integer")
        self.device = device
        self.serial = serial
        self._scan_workers = scan_workers
        self._progress_interval = float(progress_interval)
        self._gateway = gateway or AsyncAdbGateway(
            serial,
            host=host,
            port=port,
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
            write_timeout=write_timeout,
            max_connections=max_connections,
        )
        self._path_map = AndroidPathMap(device)
        self._probe = CapabilityProbe(self._gateway)
        self._local = local_backend or WindowsLocalBackend()
        self._coordination = asyncio.Lock()
        self._closed = False

    @property
    def device_id(self) -> DeviceId:
        """Identifier of the bound device descriptor."""
        return self.device.device_id

    async def close(self) -> None:
        """Close the gateway; sessions already own and close their sockets."""
        if self._closed:
            return
        self._closed = True
        await self._gateway.close()

    def _ensure_open(self) -> None:
        """Reject operations after the adapter has been closed."""
        if self._closed:
            raise AdbConfigurationError("AndroidDevice is closed")

    async def scan(
        self,
        path: CanonicalPath,
        *,
        on_progress: ScanProgressCallback | None = None,
    ) -> ScanResult:
        """Observe a canonical subtree in every root of its slot."""
        self._ensure_open()
        async with self._coordination:
            paths = canonical_paths(self.device, path)
            await self._probe.require_listing()
            mapping = await self._path_map.ensure(self._gateway, require_all=False)
            jobs, initial = build_jobs(self.device, self._path_map, paths, mapping)
            outcome = await scan_jobs(
                self._gateway,
                self.device,
                self._path_map,
                jobs,
                on_progress=on_progress,
                scan_workers=self._scan_workers,
                progress_interval=self._progress_interval,
                initial_issues=initial,
            )
            return ScanResult(
                entries=tuple(
                    DeviceLocation(device_id=self.device.device_id, raw_path=str(fact.path)) for fact in outcome.facts
                ),
                issues=outcome.issues,
            )

    async def full_scan(self, *, on_progress: ScanProgressCallback | None = None) -> ScanResult:
        """Observe every non-excluded managed root."""
        self._ensure_open()
        async with self._coordination:
            paths = all_scan_roots(self.device)
            await self._probe.require_listing()
            mapping = await self._path_map.ensure(self._gateway, require_all=False)
            jobs, initial = build_jobs(self.device, self._path_map, paths, mapping)
            outcome = await scan_jobs(
                self._gateway,
                self.device,
                self._path_map,
                jobs,
                on_progress=on_progress,
                scan_workers=self._scan_workers,
                progress_interval=self._progress_interval,
                initial_issues=initial,
            )
            return ScanResult(
                entries=tuple(
                    DeviceLocation(device_id=self.device.device_id, raw_path=str(fact.path)) for fact in outcome.facts
                ),
                issues=outcome.issues,
            )

    async def exists(self, location: DeviceLocation) -> bool:
        """Tell whether a regular file exists at the location."""
        self._ensure_open()
        async with self._coordination:
            return await _operations.exists(self._gateway, self.device, self._path_map, location, self._probe)

    async def push(
        self,
        local: Path,
        location: DeviceLocation,
        *,
        expected: FilePrecondition,
    ) -> None:
        """Upload a local file without replacing an existing target."""
        self._ensure_open()
        async with self._coordination:
            await _operations.push(
                self._gateway,
                self.device,
                self._path_map,
                local,
                location,
                expected,
                self._probe,
                self._local,
            )

    async def pull(
        self,
        location: DeviceLocation,
        local: Path,
        *,
        expected: FilePrecondition,
    ) -> None:
        """Download a remote file without replacing an existing local target."""
        self._ensure_open()
        async with self._coordination:
            await _operations.pull(
                self._gateway,
                self.device,
                self._path_map,
                location,
                local,
                expected,
                self._probe,
                self._local,
            )

    async def link(
        self,
        source: DeviceLocation,
        target: DeviceLocation,
        expected: FilePrecondition,
    ) -> None:
        """Create a verified hard link between two configured Android paths."""
        self._ensure_open()
        async with self._coordination:
            await _operations.link(
                self._gateway,
                self.device,
                self._path_map,
                source,
                target,
                expected,
                self._probe,
            )

    async def remove(self, location: DeviceLocation, *, expected: FilePrecondition) -> None:
        """Delete a regular file if it still matches the observed target state."""
        self._ensure_open()
        async with self._coordination:
            await _operations.remove(self._gateway, self.device, self._path_map, location, expected, self._probe)

    async def read_slice(self, location: DeviceLocation, offset: int, size: int) -> bytes:
        """Read a binary slice for hashing."""
        self._ensure_open()
        async with self._coordination:
            return await _operations.read_slice(
                self._gateway,
                self.device,
                self._path_map,
                location,
                offset,
                size,
                self._probe,
            )

    async def take_snapshot(
        self,
        path: CanonicalPath | None = None,
        *,
        on_progress: ScanProgressCallback | None = None,
    ) -> SnapshotResult:
        """Observe the whole library or one canonical folder in every mirror."""
        self._ensure_open()
        async with self._coordination:
            if path is None:
                scope_paths = tuple(
                    PurePosixPath(device_path(DeviceKind.ANDROID, root.raw)) for root in self.device.roots
                )
                job_paths = all_scan_roots(self.device)
                excluded = tuple(root.raw for root in self.device.excluded)
            else:
                scope_paths = canonical_paths(self.device, path)
                job_paths = scope_paths
                excluded = relevant_exclusions(self.device, scope_paths)
            await self._probe.require_listing()
            mapping = await self._path_map.ensure(self._gateway, require_all=False)
            jobs, initial = build_jobs(self.device, self._path_map, job_paths, mapping)
            outcome = await scan_jobs(
                self._gateway,
                self.device,
                self._path_map,
                jobs,
                on_progress=on_progress,
                scan_workers=self._scan_workers,
                progress_interval=self._progress_interval,
                initial_issues=initial,
            )
            snapshot = DeviceSnapshot(
                device_id=self.device.device_id,
                taken_at=datetime.now(UTC),
                entries=tuple(self._snapshot_entry(fact) for fact in outcome.facts),
                kind=DeviceKind.ANDROID,
                scope=tuple(str(scope_path) for scope_path in scope_paths),
                scope_kind=SnapshotScopeKind.LIBRARY,
                excluded=excluded,
                complete=not outcome.issues,
            )
            return SnapshotResult(snapshot=snapshot, issues=outcome.issues)

    async def take_snapshot_for(
        self,
        locations: Iterable[DeviceLocation],
        *,
        on_progress: ScanProgressCallback | None = None,
    ) -> SnapshotResult:
        """Observe explicit locations in one pass, keeping absent paths in scope."""
        self._ensure_open()
        async with self._coordination:
            unique: dict[str, PurePosixPath] = {}
            for location in tuple(locations):
                configured = validate_device_location(self.device, location)
                unique.setdefault(path_sort_key(configured), configured)
            paths = tuple(unique[key] for key in sorted(unique))
            if paths:
                await self._probe.base()
            mapping = await self._path_map.ensure(self._gateway, require_all=False) if paths else {}
            outcome = await observe_locations(
                self._gateway,
                self.device,
                self._path_map,
                paths,
                mapping,
                on_progress=on_progress,
                progress_interval=self._progress_interval,
            )
            snapshot = DeviceSnapshot(
                device_id=self.device.device_id,
                taken_at=datetime.now(UTC),
                entries=tuple(self._snapshot_entry(fact) for fact in outcome.facts),
                kind=DeviceKind.ANDROID,
                scope=tuple(str(path) for path in paths),
                scope_kind=SnapshotScopeKind.LOCATIONS,
                excluded=(),
                complete=not outcome.issues,
            )
            return SnapshotResult(snapshot=snapshot, issues=outcome.issues)

    async def take_flat_proof(self, roots: tuple[DeviceRoot, ...]) -> SnapshotResult:
        """Prove one flat basename space with bounded recursive listings."""
        self._ensure_open()
        async with self._coordination:
            await self._probe.base()
            return await _flat_evidence.take_flat_proof(
                self._gateway,
                self.device,
                self._path_map,
                roots,
            )

    async def playlist_replace_supported(self, location: DeviceLocation) -> bool:
        """Probe guarded no-copy playlist replacement on the target root."""
        self._ensure_open()
        async with self._coordination:
            from syncope.infra.adb.playlist_publish import replace_supported

            return await replace_supported(self._gateway, self.device, self._path_map, self._probe, location)

    async def read_playlist(
        self,
        location: DeviceLocation,
        expected: FilePrecondition,
        *,
        max_bytes: int,
    ) -> bytes:
        """Read one bounded playlist under the same coordination lock."""
        self._ensure_open()
        async with self._coordination:
            from syncope.infra.adb.playlist_publish import read_playlist

            return await read_playlist(
                self._gateway,
                self.device,
                self._path_map,
                self._probe,
                location,
                expected,
                max_bytes,
            )

    async def replace_playlist(self, request: PlaylistReplaceRequest) -> None:
        """Perform one guarded Android playlist replacement under the lock."""
        self._ensure_open()
        async with self._coordination:
            from syncope.infra.adb.playlist_publish import replace_playlist

            await replace_playlist(
                self._gateway,
                self.device,
                self._path_map,
                self._probe,
                request,
            )

    def _snapshot_entry(self, fact: FileFact) -> TrackSnapshot:
        """Build one snapshot entry from an observed file fact."""
        return TrackSnapshot(
            location=DeviceLocation(device_id=self.device.device_id, raw_path=str(fact.path)),
            size=fact.size,
            modified_at=fact.modified_at,
        )
