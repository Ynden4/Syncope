"""Unit tests for Omni-Delete plans (ADR-0011)."""

import pytest

from factories.devices import make_device_id
from factories.paths import make_location
from factories.tracks import make_track
from syncope.domain.deletion.errors import InvalidDeletionStepError, UnscannedTrackError
from syncope.domain.deletion.models import (
    DeletionPlan,
    DeletionStep,
    DeletionStepRecord,
    DeletionStepStatus,
)


class TestDeletionStepRecord:
    """Each step requires exactly the target kind it operates on."""

    def test_database_step_defaults(self) -> None:
        record = DeletionStepRecord(DeletionStep.MARK_DB_DELETED)

        assert record.target is None
        assert record.status is DeletionStepStatus.PENDING
        assert record.error is None

    def test_delete_file_step_with_location(self) -> None:
        location = make_location()

        assert DeletionStepRecord(DeletionStep.DELETE_FILE, target=location).target == location

    def test_delete_file_step_without_location_is_rejected(self) -> None:
        with pytest.raises(InvalidDeletionStepError):
            DeletionStepRecord(DeletionStep.DELETE_FILE)

    def test_delete_file_step_with_device_id_is_rejected(self) -> None:
        with pytest.raises(InvalidDeletionStepError):
            DeletionStepRecord(DeletionStep.DELETE_FILE, target=make_device_id("pc"))

    def test_purge_step_with_device_id(self) -> None:
        device_id = make_device_id("pc")

        assert DeletionStepRecord(DeletionStep.PURGE_PLAYLISTS, target=device_id).target == device_id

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


class TestDeletionPlan:
    """The default plan marks the database, deletes every file and purges playlists."""

    @staticmethod
    def _plan_with(*locations: tuple[str, str]) -> DeletionPlan:
        return DeletionPlan.for_track(
            make_track(locations=frozenset(make_location(device, raw) for device, raw in locations)),
            playlist_devices=(),
        )

    def test_plan_keeps_only_stable_track_identity(self) -> None:
        track = make_track(locations=frozenset({make_location()}))

        assert DeletionPlan.for_track(track, playlist_devices=()).track_id == track.track_id

    def test_unscanned_track_cannot_be_planned(self) -> None:
        with pytest.raises(UnscannedTrackError):
            DeletionPlan.for_track(make_track(locations=None), playlist_devices=())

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


class TestDeletionPlanProgress:
    """Completion and retry sets are derived from the step statuses."""

    @staticmethod
    def _plan() -> DeletionPlan:
        return DeletionPlan.for_track(
            make_track(locations=frozenset({make_location("pc", r"C:\Music\a.mp3")})),
            playlist_devices=(),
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
