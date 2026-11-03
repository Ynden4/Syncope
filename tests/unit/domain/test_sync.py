"""Unit tests for synchronization planning models (ADR-0010)."""

import dataclasses

import pytest

from factories.devices import make_android_device, make_windows_device
from factories.paths import make_canonical, make_location
from factories.snapshots import DEFAULT_TAKEN_AT
from syncope.domain.devices.models import DeviceId
from syncope.domain.sync.errors import InvalidSyncActionError
from syncope.domain.sync.models import (
    FileStructureMode,
    SyncAction,
    SyncActionKind,
    SyncConflict,
    SyncPlan,
    SyncTopology,
)


class TestSyncEnums:
    """Topology, layout and action kinds are fixed string identifiers."""

    @pytest.mark.parametrize(
        ("topology", "expected"),
        [
            (SyncTopology.MASTER_ANDROID, "master_android"),
            (SyncTopology.MASTER_PC, "master_pc"),
            (SyncTopology.BIDIRECTIONAL, "bidirectional"),
        ],
    )
    def test_topologies(self, topology: SyncTopology, expected: str) -> None:
        assert topology.value == expected

    @pytest.mark.parametrize(
        ("mode", "expected"),
        [(FileStructureMode.FLAT, "flat"), (FileStructureMode.PRESERVE_TREE, "preserve_tree")],
    )
    def test_file_structure_modes(self, mode: FileStructureMode, expected: str) -> None:
        assert mode.value == expected

    @pytest.mark.parametrize(
        ("kind", "expected"),
        [(SyncActionKind.COPY, "copy"), (SyncActionKind.DELETE, "delete"), (SyncActionKind.SKIP, "skip")],
    )
    def test_action_kinds(self, kind: SyncActionKind, expected: str) -> None:
        assert kind.value == expected


class TestSyncAction:
    """Copy needs a different source device; delete must not carry one."""

    def test_copy_from_another_device(self) -> None:
        path = make_canonical("music", "Artist/song.mp3")
        action = SyncAction(
            kind=SyncActionKind.COPY,
            path=path,
            target=make_location("phone", "/Music/song.mp3"),
            source=make_location("pc"),
            expected_size=100,
            expected_modified_at=DEFAULT_TAKEN_AT,
        )

        assert action.kind is SyncActionKind.COPY
        assert action.path == path
        assert action.target == make_location("phone", "/Music/song.mp3")
        assert action.source == make_location("pc")

    def test_copy_without_source_is_rejected(self) -> None:
        with pytest.raises(InvalidSyncActionError):
            SyncAction(
                kind=SyncActionKind.COPY, path=make_canonical(), target=make_location("phone", "/Music/song.mp3")
            )

    def test_copy_onto_the_same_device_is_rejected(self) -> None:
        with pytest.raises(InvalidSyncActionError):
            SyncAction(
                kind=SyncActionKind.COPY,
                path=make_canonical(),
                target=make_location(),
                source=make_location(),
                expected_size=100,
                expected_modified_at=DEFAULT_TAKEN_AT,
            )

    def test_delete_without_source(self) -> None:
        action = SyncAction(
            kind=SyncActionKind.DELETE,
            path=make_canonical(),
            target=make_location(),
            expected_size=100,
            expected_modified_at=DEFAULT_TAKEN_AT,
        )

        assert action.source is None

    def test_delete_with_source_is_rejected(self) -> None:
        with pytest.raises(InvalidSyncActionError):
            SyncAction(
                kind=SyncActionKind.DELETE,
                path=make_canonical(),
                target=make_location(),
                source=make_location("phone", "/Music/song.mp3"),
            )

    def test_skip_needs_no_source(self) -> None:
        assert SyncAction(kind=SyncActionKind.SKIP, path=make_canonical(), target=make_location()).source is None

    def test_action_is_frozen(self) -> None:
        action = SyncAction(kind=SyncActionKind.SKIP, path=make_canonical(), target=make_location())

        with pytest.raises(dataclasses.FrozenInstanceError):
            action.target = make_location("phone", "/Music/song.mp3")


class TestSyncConflictAndPlan:
    """A plan collects ordered actions and unresolved conflicts."""

    def test_conflict_keeps_both_sides(self) -> None:
        path = make_canonical("music", "Artist/song.mp3")
        conflict = SyncConflict(path=path, left=_device("pc"), right=_device("phone"))

        assert conflict.path == path
        assert conflict.left == _device("pc")
        assert conflict.right == _device("phone")

    def test_empty_plan(self) -> None:
        plan = SyncPlan(topology=SyncTopology.BIDIRECTIONAL)

        assert plan.actions == []
        assert plan.conflicts == []

    def test_plan_accumulates_actions_in_order(self) -> None:
        first = SyncAction(kind=SyncActionKind.SKIP, path=make_canonical("music", "a.mp3"), target=make_location())
        second = SyncAction(
            kind=SyncActionKind.DELETE,
            path=make_canonical("music", "b.mp3"),
            target=make_location(),
            expected_size=100,
            expected_modified_at=DEFAULT_TAKEN_AT,
        )
        plan = SyncPlan(topology=SyncTopology.MASTER_PC)

        plan.actions.append(first)
        plan.actions.append(second)

        assert plan.actions == [first, second]
        assert plan.topology is SyncTopology.MASTER_PC


def _device(value: str) -> DeviceId:
    """Device id shortcut for sync actions."""
    return DeviceId(value=value)


class TestSyncPlanExecutionValidation:
    """Source lifetime, created paths and canonical consistency are checked."""

    @staticmethod
    def _copy(
        source: str = "C:/Music/Artist/song.mp3",
        target: str = "/storage/emulated/0/Music/song.mp3",
    ) -> SyncAction:
        return SyncAction(
            kind=SyncActionKind.COPY,
            path=make_canonical("music", "Artist/song.mp3"),
            target=make_location("phone", target),
            source=make_location("pc", source),
            expected_size=100,
            expected_modified_at=DEFAULT_TAKEN_AT,
        )

    @staticmethod
    def _delete(target: str = "C:/Music/Artist/song.mp3") -> SyncAction:
        return SyncAction(
            kind=SyncActionKind.DELETE,
            path=make_canonical("music", "Artist/song.mp3"),
            target=make_location("pc", target),
            expected_size=100,
            expected_modified_at=DEFAULT_TAKEN_AT,
        )

    def test_delete_before_later_copy_is_rejected(self) -> None:
        plan = SyncPlan(SyncTopology.MASTER_PC, actions=[self._delete(), self._copy()])

        with pytest.raises(InvalidSyncActionError):
            plan.validate_for_execution([make_windows_device(), make_android_device()])

    def test_copy_then_delete_is_allowed_under_fail_stop(self) -> None:
        plan = SyncPlan(SyncTopology.MASTER_PC, actions=[self._copy(), self._delete()])

        plan.validate_for_execution([make_windows_device(), make_android_device()])

    def test_windows_case_alias_does_not_bypass_source_lifetime(self) -> None:
        plan = SyncPlan(
            SyncTopology.MASTER_PC,
            actions=[self._delete(r"c:\music\ARTIST\SONG.MP3"), self._copy()],
        )

        with pytest.raises(InvalidSyncActionError):
            plan.validate_for_execution([make_windows_device(), make_android_device()])

    def test_flat_target_with_a_different_relative_path_is_valid(self) -> None:
        action = self._copy(target="/storage/emulated/0/Music/renamed.mp3")
        plan = SyncPlan(SyncTopology.MASTER_PC, actions=[action])

        plan.validate_for_execution([make_windows_device(), make_android_device()])

    def test_copy_source_created_by_another_action_is_rejected(self) -> None:
        first = self._copy(
            source="C:/Music/Artist/song.mp3",
            target="/storage/emulated/0/Music/Artist/song.mp3",
        )
        second = SyncAction(
            kind=SyncActionKind.COPY,
            path=make_canonical("music", "Artist/song.mp3"),
            target=make_location("pc", "C:/Music/other.mp3"),
            source=make_location("phone", "/storage/emulated/0/Music/Artist/song.mp3"),
            expected_size=100,
            expected_modified_at=DEFAULT_TAKEN_AT,
        )
        plan = SyncPlan(SyncTopology.MASTER_PC, actions=[first, second])

        with pytest.raises(InvalidSyncActionError):
            plan.validate_for_execution([make_windows_device(), make_android_device()])

    def test_delete_canonical_path_must_match_its_target(self) -> None:
        action = dataclasses.replace(self._delete(), path=make_canonical("music", "Other/song.mp3"))
        plan = SyncPlan(SyncTopology.MASTER_PC, actions=[action])

        with pytest.raises(InvalidSyncActionError):
            plan.validate_for_execution([make_windows_device()])

    def test_copy_canonical_path_must_match_its_source(self) -> None:
        action = dataclasses.replace(self._copy(), path=make_canonical("music", "Other/song.mp3"))
        plan = SyncPlan(SyncTopology.MASTER_PC, actions=[action])

        with pytest.raises(InvalidSyncActionError):
            plan.validate_for_execution([make_windows_device(), make_android_device()])

    def test_copy_target_must_keep_the_action_slot(self) -> None:
        from factories.devices import ANDROID_ROOT, make_root

        phone = make_android_device(
            roots=(make_root(ANDROID_ROOT, "music"), make_root("/storage/emulated/0/Other", "other")),
            target_root=make_root(ANDROID_ROOT, "music"),
        )
        action = SyncAction(
            SyncActionKind.COPY,
            make_canonical("music", "Artist/song.mp3"),
            make_location("phone", "/storage/emulated/0/Other/song.mp3"),
            make_location("pc"),
            100,
            DEFAULT_TAKEN_AT,
        )
        plan = SyncPlan(SyncTopology.MASTER_PC, actions=[action])

        with pytest.raises(InvalidSyncActionError):
            plan.validate_for_execution([make_windows_device(), phone])
