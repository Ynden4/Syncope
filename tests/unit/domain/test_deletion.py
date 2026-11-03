"""Unit tests for Omni-Delete plans (ADR-0011)."""

from dataclasses import replace

import pytest

from factories.devices import make_android_device, make_device_id, make_windows_device
from factories.paths import make_location
from factories.snapshots import DEFAULT_TAKEN_AT
from factories.tracks import make_track
from syncope.domain.deletion.errors import InvalidDeletionStepError, UnscannedTrackError
from syncope.domain.deletion.models import (
    DeletionPlan,
    DeletionStep,
    DeletionStepRecord,
    DeletionStepStatus,
)
from syncope.domain.devices.scan import FilePrecondition


def make_precondition(size: int = 1) -> FilePrecondition:
    """Observed file state used by destructive steps."""
    return FilePrecondition(size=size, modified_at=DEFAULT_TAKEN_AT)


class TestDeletionStepRecord:
    """Each step requires exactly the target kind and precondition it operates on."""

    def test_database_step_defaults(self) -> None:
        record = DeletionStepRecord(DeletionStep.MARK_DB_DELETED)

        assert record.target is None
        assert record.expected is None
        assert record.status is DeletionStepStatus.PENDING
        assert record.error is None

    def test_delete_file_step_with_location_and_precondition(self) -> None:
        location = make_location()
        expected = make_precondition()

        record = DeletionStepRecord(DeletionStep.DELETE_FILE, target=location, expected=expected)

        assert record.target == location
        assert record.expected == expected

    def test_delete_file_step_without_precondition_is_rejected(self) -> None:
        with pytest.raises(InvalidDeletionStepError):
            DeletionStepRecord(DeletionStep.DELETE_FILE, target=make_location())

    def test_delete_file_step_without_location_is_rejected(self) -> None:
        with pytest.raises(InvalidDeletionStepError):
            DeletionStepRecord(DeletionStep.DELETE_FILE, expected=make_precondition())

    def test_delete_file_step_with_device_id_is_rejected(self) -> None:
        with pytest.raises(InvalidDeletionStepError):
            DeletionStepRecord(
                DeletionStep.DELETE_FILE,
                target=make_device_id("pc"),
                expected=make_precondition(),
            )

    def test_purge_step_with_device_id(self) -> None:
        device_id = make_device_id("pc")

        assert DeletionStepRecord(DeletionStep.PURGE_PLAYLISTS, target=device_id).target == device_id

    def test_purge_step_with_precondition_is_rejected(self) -> None:
        with pytest.raises(InvalidDeletionStepError):
            DeletionStepRecord(
                DeletionStep.PURGE_PLAYLISTS,
                target=make_device_id("pc"),
                expected=make_precondition(),
            )

    def test_purge_step_without_device_id_is_rejected(self) -> None:
        with pytest.raises(InvalidDeletionStepError):
            DeletionStepRecord(DeletionStep.PURGE_PLAYLISTS)

    def test_purge_step_with_location_is_rejected(self) -> None:
        with pytest.raises(InvalidDeletionStepError):
            DeletionStepRecord(DeletionStep.PURGE_PLAYLISTS, target=make_location())

    @pytest.mark.parametrize("target_kind", ["device", "location"])
    def test_database_step_must_not_have_a_target(self, target_kind: str) -> None:
        target = make_device_id("pc") if target_kind == "device" else make_location()

        with pytest.raises(InvalidDeletionStepError):
            DeletionStepRecord(DeletionStep.MARK_DB_DELETED, target=target)

    def test_step_status_and_error_are_mutable_for_the_journal(self) -> None:
        record = DeletionStepRecord(DeletionStep.MARK_DB_DELETED)

        record.status = DeletionStepStatus.FAILED
        record.error = "database is locked"

        assert record.status is DeletionStepStatus.FAILED
        assert record.error == "database is locked"

    def test_step_target_and_precondition_are_immutable(self) -> None:
        record = DeletionStepRecord(DeletionStep.DELETE_FILE, target=make_location(), expected=make_precondition())

        with pytest.raises(AttributeError):
            record.expected = make_precondition(size=2)
        with pytest.raises(AttributeError):
            record.target = make_location("phone", "/storage/a.mp3")


class TestDeletionPlan:
    """The default plan marks the database, deletes every file and purges playlists."""

    @staticmethod
    def _plan_with(*locations: tuple[str, str], playlist_devices: tuple[str, ...] = ()) -> DeletionPlan:
        track = make_track(locations=frozenset(make_location(device, raw) for device, raw in locations))
        preconditions = {
            location: make_precondition()
            for location in track.locations or frozenset()  # type: ignore[union-attr]
        }
        return DeletionPlan.for_track(
            track,
            playlist_devices=tuple(make_device_id(value) for value in playlist_devices),
            preconditions=preconditions,
            devices=(make_windows_device(), make_android_device()),
        )

    def test_plan_keeps_only_stable_track_identity(self) -> None:
        track = make_track(locations=frozenset({make_location()}))
        plan = DeletionPlan.for_track(
            track,
            playlist_devices=(),
            preconditions={make_location(): make_precondition()},
            devices=(make_windows_device(),),
        )

        assert plan.track_id == track.track_id

    def test_unscanned_track_cannot_be_planned(self) -> None:
        with pytest.raises(UnscannedTrackError):
            DeletionPlan.for_track(
                make_track(locations=None),
                playlist_devices=(),
                preconditions={},
                devices=(make_windows_device(),),
            )

    def test_track_present_nowhere_is_marked_only(self) -> None:
        plan = self._plan_with()

        assert plan.steps == (DeletionStepRecord(DeletionStep.MARK_DB_DELETED),)
        assert not plan.is_complete

    def test_steps_follow_the_execution_order(self) -> None:
        plan = self._plan_with(
            ("phone", "/storage/emulated/0/Music/b.mp3"),
            ("pc", r"C:\Music\b.mp3"),
            ("pc", r"C:\Music\a.mp3"),
        )

        assert [(record.step, record.target) for record in plan.steps] == [
            (DeletionStep.MARK_DB_DELETED, None),
            (DeletionStep.DELETE_FILE, make_location("pc", r"C:\Music\a.mp3")),
            (DeletionStep.DELETE_FILE, make_location("pc", r"C:\Music\b.mp3")),
            (DeletionStep.DELETE_FILE, make_location("phone", "/storage/emulated/0/Music/b.mp3")),
            (DeletionStep.PURGE_PLAYLISTS, make_device_id("pc")),
            (DeletionStep.PURGE_PLAYLISTS, make_device_id("phone")),
        ]

    def test_plan_is_deterministic_for_unordered_locations(self) -> None:
        first = self._plan_with(("pc", r"C:\Music\a.mp3"), ("phone", "/storage/a.mp3"))
        second = self._plan_with(("phone", "/storage/a.mp3"), ("pc", r"C:\Music\a.mp3"))

        assert [(record.step, record.target) for record in first.steps] == [
            (record.step, record.target) for record in second.steps
        ]

    def test_playlists_are_purged_once_per_device(self) -> None:
        plan = self._plan_with(("pc", r"C:\Music\a.mp3"), ("pc", r"C:\Music\b.mp3"))

        purge_steps = [record for record in plan.steps if record.step is DeletionStep.PURGE_PLAYLISTS]

        assert [record.target for record in purge_steps] == [make_device_id("pc")]

    def test_missing_precondition_is_a_domain_error(self) -> None:
        track = make_track(locations=frozenset({make_location()}))

        with pytest.raises(InvalidDeletionStepError):
            DeletionPlan.for_track(
                track,
                playlist_devices=(),
                preconditions={},
                devices=(make_windows_device(),),
            )

    def test_unknown_device_is_a_domain_error(self) -> None:
        track = make_track(locations=frozenset({make_location()}))

        with pytest.raises(InvalidDeletionStepError):
            DeletionPlan.for_track(
                track,
                playlist_devices=(),
                preconditions={make_location(): make_precondition()},
                devices=(make_android_device(),),
            )

    def test_windows_equivalent_locations_are_deduplicated(self) -> None:
        first = make_location("pc", "C:/Music/a.mp3")
        second = make_location("pc", r"c:\music\A.MP3")
        track = make_track(locations=frozenset({first, second}))
        precondition = make_precondition()

        plan = DeletionPlan.for_track(
            track,
            playlist_devices=(),
            preconditions={first: precondition, second: precondition},
            devices=(make_windows_device(),),
        )

        files = [record for record in plan.steps if record.step is DeletionStep.DELETE_FILE]
        assert len(files) == 1
        assert files[0].target == first

    def test_conflicting_preconditions_for_one_physical_key_are_rejected(self) -> None:
        first = make_location("pc", "C:/Music/a.mp3")
        second = make_location("pc", r"c:\music\A.MP3")
        track = make_track(locations=frozenset({first, second}))

        with pytest.raises(InvalidDeletionStepError):
            DeletionPlan.for_track(
                track,
                playlist_devices=(),
                preconditions={first: make_precondition(), second: make_precondition(size=2)},
                devices=(make_windows_device(),),
            )

    def test_manually_restored_plan_is_validated(self) -> None:
        mark = DeletionStepRecord(DeletionStep.MARK_DB_DELETED)
        with pytest.raises(InvalidDeletionStepError):
            DeletionPlan(track_id=make_track().track_id, steps=(mark, mark))
        with pytest.raises(InvalidDeletionStepError):
            DeletionPlan(track_id=make_track().track_id, steps=())
        file_step = DeletionStepRecord(DeletionStep.DELETE_FILE, target=make_location(), expected=make_precondition())
        with pytest.raises(InvalidDeletionStepError):
            DeletionPlan(track_id=make_track().track_id, steps=(mark, file_step, replace(file_step)))
        with pytest.raises(InvalidDeletionStepError):
            DeletionPlan(track_id=make_track().track_id, steps=(file_step,))


class TestDeletionPlanProgress:
    """Completion and retry sets are derived from the step statuses."""

    @staticmethod
    def _plan() -> DeletionPlan:
        location = make_location("pc", r"C:\Music\a.mp3")
        return DeletionPlan.for_track(
            make_track(locations=frozenset({location})),
            playlist_devices=(),
            preconditions={location: make_precondition()},
            devices=(make_windows_device(),),
        )

    def test_plan_is_incomplete_while_steps_are_pending(self) -> None:
        plan = self._plan()

        assert not plan.is_complete
        assert plan.remaining == list(plan.steps)

    def test_plan_is_complete_when_every_step_is_done(self) -> None:
        plan = self._plan()

        for record in plan.steps:
            record.status = DeletionStepStatus.DONE

        assert plan.is_complete
        assert plan.remaining == []

    def test_failed_steps_remain_for_retry(self) -> None:
        plan = self._plan()
        mark, delete_file, purge = plan.steps
        mark.status = DeletionStepStatus.DONE
        delete_file.status = DeletionStepStatus.FAILED
        delete_file.error = "permission denied"
        purge.status = DeletionStepStatus.DONE

        assert not plan.is_complete
        assert plan.remaining == [delete_file]

    def test_done_steps_are_excluded_from_remaining(self) -> None:
        plan = self._plan()
        plan.steps[0].status = DeletionStepStatus.DONE

        assert plan.remaining == list(plan.steps[1:])

    def test_precondition_survives_progress_changes(self) -> None:
        plan = self._plan()
        delete_file = next(record for record in plan.steps if record.step is DeletionStep.DELETE_FILE)
        expected = delete_file.expected

        delete_file.status = DeletionStepStatus.FAILED
        delete_file.error = "retry later"

        assert delete_file.expected is expected

    def test_plan_round_trips_through_a_plain_test_record(self) -> None:
        plan = self._plan()
        serialized = [
            {
                "step": record.step.value,
                "target": record.target,
                "expected": record.expected,
                "status": record.status.value,
                "error": record.error,
            }
            for record in plan.steps
        ]
        restored = DeletionPlan(
            track_id=plan.track_id,
            steps=tuple(
                DeletionStepRecord(
                    step=DeletionStep(item["step"]),
                    target=item["target"],
                    expected=item["expected"],
                    status=DeletionStepStatus(item["status"]),
                    error=item["error"],
                )
                for item in serialized
            ),
        )

        assert restored == plan

    def test_replacement_with_new_facts_does_not_match_old_precondition(self) -> None:
        old = make_precondition()
        replacement = replace(
            old, size=old.size + 1, modified_at=old.modified_at.replace(second=old.modified_at.second + 1)
        )

        assert replacement != old
