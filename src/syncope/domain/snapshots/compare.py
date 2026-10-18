"""Comparison of two device snapshots (ADR-0010)."""

from syncope.domain.snapshots.errors import SnapshotDeviceMismatchError
from syncope.domain.snapshots.models import DeviceSnapshot, SnapshotDiff, TrackSnapshot


def compare_snapshots(old: DeviceSnapshot, new: DeviceSnapshot) -> SnapshotDiff:
    """Compare two snapshots of one device, matching entries by raw path.

    An entry counts as `modified` when its size or modification time differs;
    probe-only fields (bitrate, duration) are ignored so that lazy probing
    does not look like a change. Paths are expected to be unique within a
    snapshot. Entries come out in deterministic (path-sorted) order.
    """
    if old.device_id != new.device_id:
        raise SnapshotDeviceMismatchError("cannot compare snapshots of different devices")
    old_by_path = {entry.location.raw_path: entry for entry in old.entries}
    new_by_path = {entry.location.raw_path: entry for entry in new.entries}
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
