"""Windows filesystem transport for a storage node (ADR-0008, ADR-0020, ADR-0022)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath

from syncope.domain.devices.models import Device, DeviceId, DeviceKind, device_path
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.devices.scan import (
    FilePrecondition,
    ScanProgressCallback,
    ScanResult,
)
from syncope.domain.paths.models import CanonicalPath, DeviceLocation
from syncope.domain.snapshots.models import (
    DeviceSnapshot,
    SnapshotResult,
    SnapshotScopeKind,
    TrackSnapshot,
)
from syncope.infra.fs._runtime import run_blocking
from syncope.infra.fs.errors import (
    DeviceBoundaryError,
    DeviceConfigurationError,
    UnsupportedDeviceKindError,
)
from syncope.infra.fs.windows import _operations, _paths, _scan, _win32
from syncope.infra.fs.windows._scan import ScanJob


class WindowsDevice(BaseDevice):
    """Direct filesystem access to a local Windows storage node.

    The adapter speaks to the Win32 filesystem API (lazy-loaded, so importing
    this module works on any platform while actual I/O is Windows-only) and
    implements the full `BaseDevice` contract: scans with coalesced progress,
    partial results with explicit issues, scoped/targeted snapshots and safe
    no-overwrite file mutations verified by preconditions.
    """

    def __init__(
        self,
        device: Device,
        *,
        scan_workers: int = 4,
        progress_interval: float = 0.1,
    ) -> None:
        """Bind the adapter to a Windows device descriptor.

        Args:
            device: Device descriptor; `kind` must be `DeviceKind.WINDOWS`.
            scan_workers: Maximum number of worker threads walking roots in
                parallel during one scan. Must be a positive integer.
            progress_interval: Minimum delay between coalesced `RUNNING`
                progress callbacks, in seconds. Must be positive.

        Raises:
            UnsupportedDeviceKindError: The descriptor is not a Windows device.
            DeviceConfigurationError: `scan_workers` or `progress_interval` is
                invalid.

        """
        if device.kind is not DeviceKind.WINDOWS:
            raise UnsupportedDeviceKindError("WindowsDevice requires a Windows device descriptor")
        if type(scan_workers) is not int or scan_workers < 1:
            raise DeviceConfigurationError("scan_workers must be a positive integer")
        if (
            isinstance(progress_interval, bool)
            or not isinstance(progress_interval, (int, float))
            or progress_interval <= 0
        ):
            raise DeviceConfigurationError("progress_interval must be positive")
        self.device = device
        self._scan_workers = scan_workers
        self._progress_interval = float(progress_interval)
        self._coordination = asyncio.Lock()

    @property
    def device_id(self) -> DeviceId:
        """Identifier of the bound device."""
        return self.device.device_id

    def _ensure_platform(self) -> None:
        """Load the Win32 API or fail explicitly on non-Windows platforms."""
        _win32.ensure_available()

    async def scan(
        self,
        path: CanonicalPath,
        *,
        on_progress: ScanProgressCallback | None = None,
    ) -> ScanResult:
        """Observe the canonical subtree in every root of its slot.

        Each mirrored root of the slot is walked once in worker threads; the
        result lists every ordinary file found plus the issues that prevented
        full coverage. Excluded folders are skipped as planned exclusions.
        """
        self._ensure_platform()
        async with self._coordination:
            paths = _paths.canonical_paths(self.device, path)
            jobs = await self._prepare_jobs(self._jobs_for_paths(paths))
            outcome = await _scan.scan_jobs(
                self.device,
                jobs,
                with_facts=False,
                on_progress=on_progress,
                scan_workers=self._scan_workers,
                progress_interval=self._progress_interval,
            )
            return ScanResult(
                entries=tuple(
                    DeviceLocation(device_id=self.device.device_id, raw_path=str(fact.path)) for fact in outcome.facts
                ),
                issues=outcome.issues,
            )

    async def full_scan(self, *, on_progress: ScanProgressCallback | None = None) -> ScanResult:
        """Observe every ordinary file under the configured device roots.

        Only `Device.roots` are walked, never arbitrary drives. Unreadable roots
        or subtrees become issues; other branches are still observed and the
        result is reported with `complete=False`.
        """
        self._ensure_platform()
        async with self._coordination:
            paths = _paths.all_scan_roots(self.device)
            jobs = await self._prepare_jobs(self._jobs_for_paths(paths))
            outcome = await _scan.scan_jobs(
                self.device,
                jobs,
                with_facts=False,
                on_progress=on_progress,
                scan_workers=self._scan_workers,
                progress_interval=self._progress_interval,
            )
            return ScanResult(
                entries=tuple(
                    DeviceLocation(device_id=self.device.device_id, raw_path=str(fact.path)) for fact in outcome.facts
                ),
                issues=outcome.issues,
            )

    async def exists(self, location: DeviceLocation) -> bool:
        """Tell whether a regular file exists at the location.

        A directory, a symlink/junction or an unavailable root is an error,
        not an absence; only a verified absence returns `False`.
        """
        self._ensure_platform()
        async with self._coordination:
            return await run_blocking(lambda stop: _operations.exists(self.device, location))

    async def push(
        self,
        local: Path,
        location: DeviceLocation,
        *,
        expected: FilePrecondition,
    ) -> None:
        """Upload a local file into the device without replacing the target.

        `expected` must still match the source file when the copy starts and
        finishes; the destination is published atomically only when it does
        not already exist.
        """
        self._ensure_platform()
        async with self._coordination:
            await run_blocking(lambda stop: _operations.push(self.device, local, location, expected, stop))

    async def pull(
        self,
        location: DeviceLocation,
        local: Path,
        *,
        expected: FilePrecondition,
    ) -> None:
        """Download a device file to a local path without replacing the target.

        `expected` must still match the remote source when the copy starts and
        finishes; the local destination is published atomically only when it
        does not already exist.
        """
        self._ensure_platform()
        async with self._coordination:
            await run_blocking(lambda stop: _operations.pull(self.device, location, local, expected, stop))

    async def remove(self, location: DeviceLocation, *, expected: FilePrecondition) -> None:
        """Delete a regular file if it still matches the observed target state."""
        self._ensure_platform()
        async with self._coordination:
            await run_blocking(lambda stop: _operations.remove(self.device, location, expected, stop))

    async def read_slice(self, location: DeviceLocation, offset: int, size: int) -> bytes:
        """Read a byte slice from a regular file for hashing (ADR-0008).

        A read past the end of the file returns a short result or `b""`;
        non-negative `offset` and `size` are required.
        """
        self._ensure_platform()
        async with self._coordination:
            return await run_blocking(lambda stop: _operations.read_slice(self.device, location, offset, size))

    async def take_snapshot(
        self,
        path: CanonicalPath | None = None,
        *,
        on_progress: ScanProgressCallback | None = None,
    ) -> SnapshotResult:
        """Observe the whole library or one canonical folder in every mirrored root.

        The single walk collects file size and modification time; probe fields
        and hashes are out of scope. The snapshot scope keeps requested paths
        even when they are absent. Incomplete snapshots stay comparable only
        after their coverage is resolved (ADR-0010).
        """
        self._ensure_platform()
        async with self._coordination:
            if path is None:
                scope_paths = tuple(
                    PureWindowsPath(device_path(DeviceKind.WINDOWS, root.raw)) for root in self.device.roots
                )
                job_paths = _paths.all_scan_roots(self.device)
                excluded = tuple(root.raw for root in self.device.excluded)
            else:
                scope_paths = _paths.canonical_paths(self.device, path)
                job_paths = scope_paths
                excluded = _paths.relevant_exclusions(self.device, scope_paths)
            jobs = await self._prepare_jobs(self._jobs_for_paths(job_paths))
            outcome = await _scan.scan_jobs(
                self.device,
                jobs,
                with_facts=True,
                on_progress=on_progress,
                scan_workers=self._scan_workers,
                progress_interval=self._progress_interval,
            )
            snapshot = DeviceSnapshot(
                device_id=self.device.device_id,
                taken_at=datetime.now(UTC),
                entries=tuple(self._snapshot_entry(fact) for fact in outcome.facts),
                kind=DeviceKind.WINDOWS,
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
        """Observe explicit file locations in one pass without a full traversal.

        The resulting snapshot keeps every requested path in `LOCATIONS` scope,
        including absent files. Requested paths inside excluded folders or
        outside managed roots are rejected instead of being reported as
        absent. Never compare this observation against a `LIBRARY` snapshot.
        """
        self._ensure_platform()
        async with self._coordination:
            unique: dict[str, PureWindowsPath] = {}
            for location in tuple(locations):
                path = _paths.validate_device_location(self.device, location)
                unique.setdefault(_paths.path_sort_key(path), path)
            paths = tuple(unique[key] for key in sorted(unique))
            outcome = await _scan.observe_locations(
                self.device,
                paths,
                on_progress=on_progress,
                progress_interval=self._progress_interval,
            )
            snapshot = DeviceSnapshot(
                device_id=self.device.device_id,
                taken_at=datetime.now(UTC),
                entries=tuple(self._snapshot_entry(fact) for fact in outcome.facts),
                kind=DeviceKind.WINDOWS,
                scope=tuple(str(path) for path in paths),
                scope_kind=SnapshotScopeKind.LOCATIONS,
                excluded=(),
                complete=not outcome.issues,
            )
            return SnapshotResult(snapshot=snapshot, issues=outcome.issues)

    def _jobs_for_paths(self, paths: tuple[PureWindowsPath, ...]) -> tuple[ScanJob, ...]:
        """Attach each physical path to its managed root as a walk job."""
        jobs: list[ScanJob] = []
        for path in paths:
            root = _paths.matching_root(self.device, path)
            if root is None:
                raise DeviceBoundaryError(f"path is outside managed roots: {path}")
            root_path = PureWindowsPath(device_path(DeviceKind.WINDOWS, root.raw))
            jobs.append(ScanJob(root=root_path, path=path, is_root=path == root_path))
        return tuple(jobs)

    async def _prepare_jobs(self, jobs: tuple[ScanJob, ...]) -> tuple[ScanJob, ...]:
        """Validate explicit targets off the event loop, then deduplicate jobs."""
        if not jobs:
            return ()
        await run_blocking(lambda stop: _scan.precheck_targets(stop, jobs))
        return _scan.normalize_jobs(jobs)

    def _snapshot_entry(self, fact: _scan.FileFact) -> TrackSnapshot:
        """Build one snapshot entry from an observed file fact."""
        return TrackSnapshot(
            location=DeviceLocation(device_id=self.device.device_id, raw_path=str(fact.path)),
            size=fact.size,
            modified_at=fact.modified_at,
        )
