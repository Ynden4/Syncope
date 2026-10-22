"""Unit tests for synchronization planning models (ADR-0010)."""

import dataclasses

import pytest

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
