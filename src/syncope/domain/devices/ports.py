"""Port contract for storage node transports (variant A: thin descriptor + rich port)."""

from abc import ABC, abstractmethod
from collections.abc import Iterable
from pathlib import Path

from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.scan import FilePrecondition, ScanProgressCallback, ScanResult
from syncope.domain.paths.models import CanonicalPath, DeviceLocation
from syncope.domain.snapshots.models import SnapshotResult


class BaseDevice(ABC):
    """Contract of a storage node transport (ADR-0008, ADR-0020, ADR-0023).

    Concrete implementations (`WindowsDevice`, `AndroidDevice`) live in
    `syncope.infra`; application services receive them via the constructor.

    File modification times are preserved up to the destination's supported
    precision. The Windows transport keeps microseconds; the Android transport
    declares whole UTC seconds for both observations and writes. No-overwrite
    is mandatory on every platform. The Android sync transport accepts remote
    paths up to 1024 bytes; longer direct operations are rejected before any
    mutation. A failed or cancelled remote mutation may
    still have produced a side effect; callers re-observe targeted paths instead
    of assuming that the file is absent or unchanged.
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
        an absence. Only a confirmed absence of the regular leaf returns
        `False`.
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

        `expected` describes the source file state observed by the caller and
        is checked against the opened local handle before and after the copy.
        The source timestamp is written to the destination at the destination's
        supported precision. An interrupted publication may leave a partial
        new file; a retry is not automatic.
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

        `expected` describes the remote source file state observed by the
        caller. The remote timestamp is written to the local temporary file
        before no-overwrite publication.
        """

    @abstractmethod
    async def remove(self, location: DeviceLocation, *, expected: FilePrecondition) -> None:
        """Delete a file if it still matches the observed target state.

        Verification and unlink are as close as the platform permits, but an
        external replacement race cannot be fully excluded without a device
        helper. A transport failure after the request may have performed the
        deletion.
        """

    @abstractmethod
    async def read_slice(self, location: DeviceLocation, offset: int, size: int) -> bytes:
        """Read a byte slice for hashing (caching pool, ADR-0008).

        Only the requested range is transferred. A range past EOF returns a
        short result or `b""`; an unsupported transport is an explicit error.
        """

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
