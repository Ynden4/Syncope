"""Unit tests for device snapshots and their comparison (ADR-0010)."""

import dataclasses
from datetime import datetime, timedelta

import pytest

from factories.paths import make_location
from factories.snapshots import DEFAULT_TAKEN_AT, make_snapshot, make_track_snapshot
from factories.tracks import make_duration
from syncope.domain.snapshots.compare import compare_snapshots
from syncope.domain.snapshots.errors import (
    InvalidDeviceSnapshotError,
    SnapshotCoverageError,
    SnapshotDeviceMismatchError,
)
from syncope.domain.snapshots.models import SnapshotDiff, TrackSnapshot
from syncope.domain.tracks.models import TrackDuration

LATER = DEFAULT_TAKEN_AT + timedelta(hours=1)


class TestTrackSnapshot:
    """A snapshot entry is an atomic file fact; probe fields are optional."""

    def test_probe_fields_default_to_none(self) -> None:
        entry = make_track_snapshot(location=make_location())

        assert entry.bitrate is None
        assert entry.duration is None

    def test_file_facts_are_kept(self) -> None:
        entry = make_track_snapshot(
            location=make_location(),
            size=1_234,
            modified_at=LATER,
            bitrate=320,
            duration=make_duration(200),
        )

        assert entry.size == 1_234
        assert entry.modified_at == LATER
        assert entry.bitrate == 320
        assert entry.duration == make_duration(200)

    def test_entry_is_frozen(self) -> None:
        entry = make_track_snapshot(location=make_location())

        with pytest.raises(dataclasses.FrozenInstanceError):
            entry.size = 10


class TestDeviceSnapshot:
    """A snapshot only contains entries of its own device."""

    def test_empty_snapshot_is_valid(self) -> None:
        snapshot = make_snapshot()

        assert snapshot.entries == ()
        assert snapshot.taken_at == DEFAULT_TAKEN_AT

    def test_entries_of_own_device_are_accepted(self) -> None:
        entry = make_track_snapshot(location=make_location("pc"))

        assert make_snapshot(device_id="pc", entries=(entry,)).entries == (entry,)

    def test_entry_of_another_device_is_rejected(self) -> None:
        foreign = make_track_snapshot(location=make_location("phone"))

        with pytest.raises(InvalidDeviceSnapshotError):
            make_snapshot(device_id="pc", entries=(foreign,))

    def test_snapshot_is_frozen(self) -> None:
        snapshot = make_snapshot()

        with pytest.raises(dataclasses.FrozenInstanceError):
            snapshot.taken_at = LATER


def _entry(
    path: str,
    *,
    size: int = 1_000,
    modified_at: datetime = DEFAULT_TAKEN_AT,
    bitrate: int | None = None,
    duration: TrackDuration | None = None,
) -> TrackSnapshot:
    """Build a `pc` snapshot entry for the given raw path."""
    return make_track_snapshot(
        location=make_location("pc", path),
        size=size,
        modified_at=modified_at,
        bitrate=bitrate,
        duration=duration,
    )


class TestCompareSnapshots:
    """Snapshots are compared by raw path; size and modification time define modifications."""

    def test_identical_snapshots_are_unchanged(self) -> None:
        old = make_snapshot(entries=(_entry(r"C:\Music\a.mp3"),))
        new = make_snapshot(entries=(_entry(r"C:\Music\a.mp3"),), taken_at=LATER)

        diff = compare_snapshots(old, new)

        assert isinstance(diff, SnapshotDiff)
        assert diff.added == ()
        assert diff.removed == ()
        assert diff.modified == ()
        assert len(diff.unchanged) == 1

    def test_empty_snapshots(self) -> None:
        diff = compare_snapshots(make_snapshot(), make_snapshot(taken_at=LATER))

        assert diff == SnapshotDiff(added=(), removed=(), modified=(), unchanged=())

    def test_added_files(self) -> None:
        old = make_snapshot()
        new = make_snapshot(entries=(_entry(r"C:\Music\new.mp3"),), taken_at=LATER)

        diff = compare_snapshots(old, new)

        assert [entry.location.raw_path for entry in diff.added] == [r"C:\Music\new.mp3"]
        assert diff.removed == ()
        assert diff.modified == ()

    def test_removed_files(self) -> None:
        old = make_snapshot(entries=(_entry(r"C:\Music\gone.mp3"),))
        new = make_snapshot(taken_at=LATER)

        diff = compare_snapshots(old, new)

        assert [entry.location.raw_path for entry in diff.removed] == [r"C:\Music\gone.mp3"]
        assert diff.added == ()

    def test_size_change_is_a_modification(self) -> None:
        before = _entry(r"C:\Music\a.mp3", size=1_000)
        after = _entry(r"C:\Music\a.mp3", size=2_000)

        diff = compare_snapshots(make_snapshot(entries=(before,)), make_snapshot(entries=(after,), taken_at=LATER))

        assert diff.modified == ((before, after),)
        assert diff.unchanged == ()

    def test_modification_time_change_is_a_modification(self) -> None:
        before = _entry(r"C:\Music\a.mp3")
        after = _entry(r"C:\Music\a.mp3", modified_at=LATER)

        diff = compare_snapshots(make_snapshot(entries=(before,)), make_snapshot(entries=(after,), taken_at=LATER))

        assert diff.modified == ((before, after),)

    def test_probe_only_changes_are_not_modifications(self) -> None:
        before = _entry(r"C:\Music\a.mp3")
        after = _entry(r"C:\Music\a.mp3", bitrate=320, duration=make_duration(200))

        diff = compare_snapshots(make_snapshot(entries=(before,)), make_snapshot(entries=(after,), taken_at=LATER))

        assert diff.modified == ()
        assert diff.unchanged == (after,)

    def test_entries_are_reported_in_path_order(self) -> None:
        old = make_snapshot(entries=(_entry(r"C:\Music\b.mp3"), _entry(r"C:\Music\a.mp3")))
        new = make_snapshot(
            entries=(_entry(r"C:\Music\d.mp3"), _entry(r"C:\Music\c.mp3"), _entry(r"C:\Music\a.mp3")),
            taken_at=LATER,
        )

        diff = compare_snapshots(old, new)

        assert [entry.location.raw_path for entry in diff.added] == [r"C:\Music\c.mp3", r"C:\Music\d.mp3"]
        assert [entry.location.raw_path for entry in diff.removed] == [r"C:\Music\b.mp3"]
        assert [entry.location.raw_path for entry in diff.unchanged] == [r"C:\Music\a.mp3"]

    def test_incomplete_snapshot_is_never_compared(self) -> None:
        incomplete = make_snapshot(complete=False)

        with pytest.raises(SnapshotCoverageError):
            compare_snapshots(incomplete, make_snapshot(taken_at=LATER))
        with pytest.raises(SnapshotCoverageError):
            compare_snapshots(make_snapshot(), make_snapshot(taken_at=LATER, complete=False))

    def test_snapshots_of_different_devices_cannot_be_compared(self) -> None:
        with pytest.raises(SnapshotDeviceMismatchError):
            compare_snapshots(make_snapshot(device_id="pc"), make_snapshot(device_id="phone"))

    def test_device_argument_order_is_irrelevant_for_mismatch(self) -> None:
        with pytest.raises(SnapshotDeviceMismatchError):
            compare_snapshots(make_snapshot(device_id="phone"), make_snapshot(device_id="pc"))
