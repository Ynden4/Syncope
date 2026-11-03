"""Factories for snapshot domain objects (`syncope.domain.snapshots`)."""

from datetime import UTC, datetime

from syncope.domain.devices.models import DeviceId, DeviceKind
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.snapshots.models import DeviceSnapshot, TrackSnapshot
from syncope.domain.tracks.models import TrackDuration

DEFAULT_TAKEN_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def make_track_snapshot(
    *,
    location: DeviceLocation,
    size: int = 4_000_000,
    modified_at: datetime = DEFAULT_TAKEN_AT,
    bitrate: int | None = None,
    duration: TrackDuration | None = None,
) -> TrackSnapshot:
    """Build a single file fact on a device."""
    return TrackSnapshot(
        location=location,
        size=size,
        modified_at=modified_at,
        bitrate=bitrate,
        duration=duration,
    )


def make_snapshot(
    *,
    device_id: str = "pc",
    entries: tuple[TrackSnapshot, ...] = (),
    taken_at: datetime = DEFAULT_TAKEN_AT,
    complete: bool = True,
) -> DeviceSnapshot:
    """Build a device snapshot."""
    return DeviceSnapshot(
        device_id=DeviceId(value=device_id),
        taken_at=taken_at,
        entries=entries,
        kind=DeviceKind.WINDOWS,
        scope=("C:/Music",),
        complete=complete,
    )
