"""Comparison of two device snapshots (ADR-0010)."""

from syncope.domain.devices.models import path_key
from syncope.domain.snapshots.errors import SnapshotCoverageError, SnapshotDeviceMismatchError
from syncope.domain.snapshots.models import DeviceSnapshot, SnapshotDiff, TrackSnapshot


def compare_snapshots(old: DeviceSnapshot, new: DeviceSnapshot) -> SnapshotDiff:
    """Compare complete snapshots with identical coverage using platform path keys.

    An entry counts as `modified` when its size or modification time differs;
    probe-only fields (bitrate, duration) are ignored so that lazy probing
    does not look like a change. Paths are expected to be unique within a
    snapshot. Entries come out in deterministic (path-sorted) order.
    """
    if old.device_id != new.device_id:
        raise SnapshotDeviceMismatchError("cannot compare snapshots of different devices")
    if old.kind is not new.kind or not old.complete or not new.complete or old.coverage != new.coverage:
        raise SnapshotCoverageError("comparison requires complete snapshots of the same platform and coverage")
    old_by_path = {path_key(old.kind, entry.location.raw_path): entry for entry in old.entries}
    new_by_path = {path_key(new.kind, entry.location.raw_path): entry for entry in new.entries}
    added = tuple(new_by_path[path] for path in sorted(new_by_path.keys() - old_by_path.keys()))
    removed = tuple(old_by_path[path] for path in sorted(old_by_path.keys() - new_by_path.keys()))
    modified: list[tuple[TrackSnapshot, TrackSnapshot]] = []
    unchanged: list[TrackSnapshot] = []
    for path in sorted(old_by_path.keys() & new_by_path.keys()):
        before, after = old_by_path[path], new_by_path[path]
        if before.size == after.size and before.modified_at == after.modified_at:
            unchanged.append(after)
        else:
            modified.append((before, after))
    return SnapshotDiff(added=added, removed=removed, modified=tuple(modified), unchanged=tuple(unchanged))
