"""Domain models for device snapshots (ADR-0010)."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from syncope.domain.devices.errors import InvalidDeviceRootsError
from syncope.domain.devices.models import DeviceId, DeviceKind, device_path, path_key
from syncope.domain.devices.scan import ScanIssue
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.snapshots.errors import InvalidDeviceSnapshotError
from syncope.domain.tracks.models import TrackDuration


@dataclass(frozen=True, slots=True)
class TrackSnapshot:
    """Atomic file fact on a device: where the file is and how it looks at scan time."""

    location: DeviceLocation
    size: int
    modified_at: datetime
    bitrate: int | None = None
    duration: TrackDuration | None = None

    def __post_init__(self) -> None:
        if self.size < 0 or (self.bitrate is not None and self.bitrate <= 0):
            raise InvalidDeviceSnapshotError("size must be non-negative and bitrate must be positive")
        if self.modified_at.utcoffset() is None:
            raise InvalidDeviceSnapshotError("file timestamps must be timezone-aware")


class SnapshotScopeKind(StrEnum):
    """Library subtrees versus an explicit set of observed file locations."""

    LIBRARY = "library"
    LOCATIONS = "locations"


@dataclass(frozen=True, slots=True)
class DeviceSnapshot:
    """Observation with explicit coverage; failed scans are incomplete by default.

    `scope` contains absolute subtree roots for LIBRARY or exact file paths for
    LOCATIONS, including requested files that were absent. `excluded` records
    skipped subtrees, so layout changes cannot masquerade as file deletions.
    """

    device_id: DeviceId
    taken_at: datetime
    entries: tuple[TrackSnapshot, ...]
    kind: DeviceKind
    scope: tuple[str, ...]
    scope_kind: SnapshotScopeKind = SnapshotScopeKind.LIBRARY
    excluded: tuple[str, ...] = ()
    complete: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "entries", tuple(self.entries))
        object.__setattr__(self, "scope", tuple(self.scope))
        object.__setattr__(self, "excluded", tuple(self.excluded))
        if self.taken_at.utcoffset() is None:
            raise InvalidDeviceSnapshotError("snapshot timestamp must be timezone-aware")
        if self.scope_kind is SnapshotScopeKind.LIBRARY and not self.scope:
            raise InvalidDeviceSnapshotError("library snapshot requires explicit roots")
        try:
            scope = tuple(device_path(self.kind, raw) for raw in self.scope)
            excluded = tuple(device_path(self.kind, raw) for raw in self.excluded)
            for entry in self.entries:
                device_path(self.kind, entry.location.raw_path)
        except InvalidDeviceRootsError as exc:
            raise InvalidDeviceSnapshotError(str(exc)) from exc
        seen: set[str] = set()
        for entry in self.entries:
            if entry.location.device_id != self.device_id:
                raise InvalidDeviceSnapshotError("snapshot entries must belong to the snapshot's device")
            path = device_path(self.kind, entry.location.raw_path)
            covered = (
                any(path.is_relative_to(root) for root in scope)
                if self.scope_kind is SnapshotScopeKind.LIBRARY
                else path in scope
            )
            if not covered or any(path.is_relative_to(root) for root in excluded):
                raise InvalidDeviceSnapshotError("snapshot entry lies outside the observed scope")
            key = path_key(self.kind, entry.location.raw_path)
            if key in seen:
                raise InvalidDeviceSnapshotError("snapshot paths must be unique under device path semantics")
            seen.add(key)

    @property
    def coverage(self) -> tuple[SnapshotScopeKind, frozenset[str], frozenset[str]]:
        """Comparable scope identity, independent of ordering and Windows case."""
        return (
            self.scope_kind,
            frozenset(path_key(self.kind, raw) for raw in self.scope),
            frozenset(path_key(self.kind, raw) for raw in self.excluded),
        )


@dataclass(frozen=True, slots=True)
class SnapshotResult:
    """A snapshot together with the observations that prevented completeness."""

    snapshot: DeviceSnapshot
    issues: tuple[ScanIssue, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "issues", tuple(self.issues))
        if self.snapshot.complete != (not self.issues):
            raise InvalidDeviceSnapshotError("snapshot completeness must match observation issues")


@dataclass(frozen=True, slots=True)
class SnapshotDiff:
    """Difference between two snapshots of one device.

    Entries are matched by platform-normalized path. `modified` holds (before, after) pairs
    where size or modification time differs; `unchanged` keeps identical
    entries present in both snapshots (useful for statistics).
    """

    added: tuple[TrackSnapshot, ...]
    removed: tuple[TrackSnapshot, ...]
    modified: tuple[tuple[TrackSnapshot, TrackSnapshot], ...]
    unchanged: tuple[TrackSnapshot, ...]
