"""Port contract for storage node transports (variant A: thin descriptor + rich port)."""

from abc import ABC, abstractmethod
from collections.abc import Iterable
from pathlib import Path

from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.scan import FilePrecondition, ScanProgressCallback, ScanResult
from syncope.domain.paths.models import CanonicalPath, DeviceLocation
from syncope.domain.snapshots.models import SnapshotResult


class BaseDevice(ABC):
    """Contract of a storage node transport (ADR-0008, ADR-0022).

    Concrete implementations (`WindowsDevice`, `AndroidDevice`) live in
    `syncope.infra`; application services receive them via the constructor.
    """

    @property
    @abstractmethod
    def device_id(self) -> DeviceId:
        """Identifier of the underlying device."""

    @abstractmethod
    async def scan(
        self,
        path: CanonicalPath,
        *,
        on_progress: ScanProgressCallback | None = None,
    ) -> ScanResult:
        """Observe the canonical subtree in every root of its slot.

        Unreadable subtrees are reported as issues and do not abort the rest
        of the scan. A result with issues is not a complete observation.
        """

    @abstractmethod
    async def full_scan(self, *, on_progress: ScanProgressCallback | None = None) -> ScanResult:
        """Observe all files under the device roots, skipping excluded folders.

        Unreadable roots or subtrees are reported as issues; other roots are
        still observed.
        """

    @abstractmethod
    async def exists(self, location: DeviceLocation) -> bool:
        """Tell whether a regular file exists at the location.

        A directory, an unsafe path or an inaccessible root is an error, not
        an absence.
        """

    @abstractmethod
    async def push(
        self,
        local: Path,
        location: DeviceLocation,
        *,
        expected: FilePrecondition,
    ) -> None:
        """Upload a local file to the device without replacing an existing target.

        `expected` describes the source file state observed by the caller.
        """

    @abstractmethod
    async def pull(
        self,
        location: DeviceLocation,
        local: Path,
        *,
        expected: FilePrecondition,
    ) -> None:
        """Download a file from the device without replacing an existing local target.

        `expected` describes the remote source file state observed by the caller.
        """

    @abstractmethod
    async def remove(self, location: DeviceLocation, *, expected: FilePrecondition) -> None:
        """Delete a file if it still matches the observed target state."""

    @abstractmethod
    async def read_slice(self, location: DeviceLocation, offset: int, size: int) -> bytes:
        """Read a byte slice for hashing (caching pool, ADR-0008)."""

    @abstractmethod
    async def take_snapshot(
        self,
        path: CanonicalPath | None = None,
        *,
        on_progress: ScanProgressCallback | None = None,
    ) -> SnapshotResult:
        """Observe the whole library or one canonical folder in every mirrored root.

        The snapshot scope keeps requested paths even when they are absent.
        Incomplete snapshots remain comparable only after coverage is resolved.
        """

    @abstractmethod
    async def take_snapshot_for(
        self,
        locations: Iterable[DeviceLocation],
        *,
        on_progress: ScanProgressCallback | None = None,
    ) -> SnapshotResult:
        """Use LOCATIONS scope containing every requested path, including absent files.

        Never compare this observation against a LIBRARY snapshot. All file
        operations must verify resolved containment and reject symlinks/junctions;
        lexical domain validation alone is not a filesystem security boundary.
        Requested paths inside excluded folders are rejected instead of being
        reported as absent.
        """
