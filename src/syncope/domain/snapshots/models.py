"""Domain models for device snapshots (ADR-0010)."""

from dataclasses import dataclass
from datetime import datetime

from syncope.domain.devices.models import DeviceId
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


@dataclass(frozen=True, slots=True)
class DeviceSnapshot:
    """Full picture of one device taken at `taken_at`."""

    device_id: DeviceId
    taken_at: datetime
    entries: tuple[TrackSnapshot, ...]

    def __post_init__(self) -> None:
        for entry in self.entries:
            if entry.location.device_id != self.device_id:
                raise InvalidDeviceSnapshotError("snapshot entries must belong to the snapshot's device")


@dataclass(frozen=True, slots=True)
class SnapshotDiff:
    """Difference between two snapshots of one device.

    Entries are matched by raw path. `modified` holds (before, after) pairs
    where size or modification time differs; `unchanged` keeps identical
    entries present in both snapshots (useful for statistics).
    """

    added: tuple[TrackSnapshot, ...]
    removed: tuple[TrackSnapshot, ...]
    modified: tuple[tuple[TrackSnapshot, TrackSnapshot], ...]
    unchanged: tuple[TrackSnapshot, ...]
