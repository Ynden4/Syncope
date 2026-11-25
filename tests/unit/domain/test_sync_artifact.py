"""Sealed sync artifact contracts: strict types, scope and execution guards."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from factories.devices import make_android_device, make_root, make_windows_device
from factories.paths import make_canonical, make_location
from syncope.domain.paths.errors import InvalidPathError
from syncope.domain.paths.normalize import location_in_root
from syncope.domain.sync.errors import InvalidSyncActionError
from syncope.domain.sync.models import (
    FileEvidence,
    FileStructureMode,
    FrozenSyncPlan,
    ResolvedSyncScope,
    SyncAction,
    SyncActionKind,
    SyncConflict,
    SyncCounts,
    SyncDeletePreview,
    SyncSlotScope,
    SyncTopology,
)

_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
_FP = "a" * 64


def _devices():
    pc_music = make_root(r"C:\Music", "music")
    phone_music = make_root("/storage/emulated/0/Music", "music")
    pc = make_windows_device(roots=(pc_music,), target_root=pc_music)
    phone = make_android_device(roots=(phone_music,), target_root=phone_music)
    return pc, phone, pc_music, phone_music


def _scope(pc_root, phone_root) -> ResolvedSyncScope:
    return ResolvedSyncScope(
        mode="all",
        slots=(
            SyncSlotScope(
                slot="music",
                left_roots=(pc_root,),
                right_roots=(phone_root,),
                left_target=pc_root,
                right_target=phone_root,
            ),
        ),
    )


def _copy_action(
    *, source: str = r"C:\Music\Artist\song.mp3", target: str = "/storage/emulated/0/Music/Artist/song.mp3"
):
    return SyncAction(
        kind=SyncActionKind.COPY,
        path=make_canonical("music", "Artist/song.mp3"),
        source=make_location("pc", source),
        target=make_location("phone", target),
        expected_size=100,
        expected_modified_at=_NOW,
        expected_sha256="b" * 64,
    )


def _plan(**changes) -> FrozenSyncPlan:
    pc, phone, pc_root, phone_root = _devices()
    values = {
        "topology": SyncTopology.MASTER_PC,
        "actions": (_copy_action(),),
        "conflicts": (),
        "plan_id": "c" * 32,
        "created_at": _NOW,
        "left_device_id": pc.device_id,
        "right_device_id": phone.device_id,
        "leader_device_id": pc.device_id,
        "structure_mode": FileStructureMode.PRESERVE_TREE,
        "scope": _scope(pc_root, phone_root),
        "config_fingerprint": _FP,
        "left_fingerprint": _FP,
        "right_fingerprint": _FP,
        "plan_fingerprint": _FP,
        "observations_complete": True,
    }
    values.update(changes)
    return FrozenSyncPlan(**values)


def test_sealed_action_rejects_bool_size_and_naive_time() -> None:
    with pytest.raises(InvalidSyncActionError):
        replace(_copy_action(), expected_size=True)
    with pytest.raises(InvalidSyncActionError):
        replace(_copy_action(), expected_modified_at=datetime(2026, 1, 1, 12, 0))


def test_sealed_action_requires_a_device_location() -> None:
    with pytest.raises(InvalidSyncActionError):
        replace(_copy_action(), source="C:/Music/Artist/song.mp3")


def test_frozen_plan_rejects_legacy_and_delete_payloads() -> None:
    with pytest.raises(InvalidSyncActionError):
        _plan(algorithm_version=1)
    delete = SyncAction(
        kind=SyncActionKind.DELETE,
        path=make_canonical("music", "Artist/song.mp3"),
        target=make_location("phone", "/storage/emulated/0/Music/Artist/song.mp3"),
        expected_size=100,
        expected_modified_at=_NOW,
    )
    with pytest.raises(InvalidSyncActionError):
        _plan(actions=(delete,))


def test_master_leader_may_be_either_selected_side_of_the_right_kind() -> None:
    pc, phone, _pc_root, _phone_root = _devices()
    action = SyncAction(
        kind=SyncActionKind.COPY,
        path=make_canonical("music", "Artist/song.mp3"),
        source=make_location("phone", "/storage/emulated/0/Music/Artist/song.mp3"),
        target=make_location("pc", r"C:\Music\Artist\song.mp3"),
        expected_size=100,
        expected_modified_at=_NOW,
    )
    plan = _plan(
        topology=SyncTopology.MASTER_ANDROID,
        actions=(action,),
        leader_device_id=phone.device_id,
    )
    plan.validate_for_execution([pc, phone])

    wrong = _plan(topology=SyncTopology.MASTER_ANDROID, leader_device_id=pc.device_id)
    with pytest.raises(InvalidSyncActionError):
        wrong.validate_for_execution([pc, phone])


def test_frozen_plan_rejects_leader_absent_from_selection() -> None:
    from syncope.domain.devices.models import DeviceId

    with pytest.raises(InvalidSyncActionError):
        _plan(leader_device_id=DeviceId("other"))


def test_copy_target_must_stay_inside_the_selected_target_root() -> None:
    with pytest.raises(InvalidSyncActionError):
        _plan(actions=(_copy_action(target="/storage/emulated/0/Other/song.mp3"),))


def test_mutable_input_cannot_mutate_the_sealed_projection() -> None:
    actions = [_copy_action()]
    conflicts: list[object] = []
    plan = _plan(actions=tuple(actions), conflicts=tuple(conflicts))
    actions.clear()
    conflicts.append("x")
    assert len(plan.actions) == 1
    assert plan.conflicts == ()


def test_location_in_root_requires_exact_owner_and_non_root_file() -> None:
    pc, _phone, pc_root, _phone_root = _devices()
    location = location_in_root(make_canonical("music", "Artist/song.mp3"), pc, pc_root)
    assert location.raw_path == r"C:\Music\Artist\song.mp3"
    with pytest.raises(InvalidPathError):
        location_in_root(make_canonical("music", ""), pc, pc_root)
    with pytest.raises(InvalidPathError):
        location_in_root(make_canonical("other", "song.mp3"), pc, pc_root)


def test_delete_preview_and_evidence_are_strict() -> None:
    evidence = FileEvidence(make_location("phone"), 10, _NOW)
    preview = SyncDeletePreview(
        path=make_canonical("music", "song.mp3"),
        target=evidence,
        leader_device_id=make_location().device_id,
        proof="exact_locations",
    )
    assert preview.target == evidence
    with pytest.raises(InvalidSyncActionError):
        FileEvidence(make_location("phone"), 10, datetime(2026, 1, 1))
    with pytest.raises(InvalidSyncActionError):
        SyncCounts(metadata_match=-1)


def test_sealed_copy_cannot_touch_conflict_evidence_or_preview_targets() -> None:
    evidence = FileEvidence(make_location("pc", r"C:\Music\Artist\song.mp3"), 10, _NOW)
    conflict = SyncConflict(
        path=make_canonical("music", "Artist/other.mp3"),
        left=make_location("pc").device_id,
        right=make_location("phone").device_id,
        left_evidence=(evidence,),
        reason="occupied_target",
        resolution="unresolved",
    )
    with pytest.raises(InvalidSyncActionError):
        _plan(conflicts=(conflict,))
