"""Promotion of fresh, proven delete previews into sealed DELETE actions."""

from __future__ import annotations

from factories.devices import make_android_device, make_root, make_windows_device
from factories.paths import make_canonical, make_location
from syncope.application.catalog_sync.task_executor import _promote_deletes
from syncope.domain.sync.models import (
    FileEvidence,
    FileStructureMode,
    FrozenSyncPlan,
    ResolvedSyncScope,
    SyncConflict,
    SyncDeletePreview,
    SyncSlotScope,
    SyncTopology,
)

_NOW = __import__("datetime").datetime(2026, 1, 1, tzinfo=__import__("datetime").UTC)


def _devices():
    pc = make_windows_device(roots=(make_root(r"C:\Music", "music"),), target_root=make_root(r"C:\Music", "music"))
    phone = make_android_device(
        roots=(make_root("/storage/emulated/0/Music", "music"),),
        target_root=make_root("/storage/emulated/0/Music", "music"),
    )
    return pc, phone


def _plan(*, previews=(), conflicts=(), observations_complete=True):
    pc, phone = _devices()
    scope = ResolvedSyncScope(
        mode="all",
        slots=(
            SyncSlotScope(
                slot="music",
                left_roots=pc.roots,
                right_roots=phone.roots,
                left_target=pc.roots[0],
                right_target=phone.roots[0],
            ),
        ),
    )
    return FrozenSyncPlan(
        topology=SyncTopology.MASTER_PC,
        actions=(),
        conflicts=tuple(conflicts),
        plan_id="c" * 32,
        created_at=_NOW,
        left_device_id=pc.device_id,
        right_device_id=phone.device_id,
        leader_device_id=pc.device_id,
        structure_mode=FileStructureMode.PRESERVE_TREE,
        scope=scope,
        config_fingerprint="a" * 64,
        left_fingerprint="a" * 64,
        right_fingerprint="a" * 64,
        plan_fingerprint="a" * 64,
        observations_complete=observations_complete,
        delete_previews=tuple(previews),
    )


def _preview(path: str = "Artist/old.mp3", *, device: str = "phone") -> SyncDeletePreview:
    if device == "phone":
        location = make_location("phone", f"/storage/emulated/0/Music/{path}")
    else:
        location = make_location("pc", rf"C:\Music\{path.replace('/', chr(92))}")
    return SyncDeletePreview(
        path=make_canonical("music", path),
        target=FileEvidence(location=location, size=7, modified_at=_NOW),
        leader_device_id=make_windows_device(roots=(make_root(r"C:\Music", "music"),)).device_id,
        proof="exact_locations",
    )


def test_valid_preview_is_promoted_with_v3_fingerprint() -> None:
    pc, phone = _devices()
    plan = _plan(previews=(_preview(),))
    promoted = _promote_deletes(plan, pc, phone)
    assert promoted.algorithm_version == 3
    assert len(promoted.delete_actions) == 1
    assert promoted.delete_actions[0].path.path.value.name == "old.mp3"
    assert promoted.plan_fingerprint != plan.plan_fingerprint


def test_leader_target_and_conflicts_are_not_promoted() -> None:
    pc, phone = _devices()
    leader_preview = _preview(device="pc")
    assert _promote_deletes(_plan(previews=(leader_preview,)), pc, phone).delete_actions == ()
    conflict = SyncConflict(
        path=make_canonical("music", "Artist/old.mp3"),
        left=pc.device_id,
        right=phone.device_id,
        reason="target_collision",
    )
    assert _promote_deletes(_plan(previews=(_preview(),), conflicts=(conflict,)), pc, phone).delete_actions == ()
    assert (
        len(_promote_deletes(_plan(previews=(_preview(),), observations_complete=False), pc, phone).delete_actions) == 1
    )


def test_duplicate_previews_are_deduplicated() -> None:
    pc, phone = _devices()
    plan = _plan(previews=(_preview(), _preview()))
    promoted = _promote_deletes(plan, pc, phone)
    assert len(promoted.delete_actions) == 1
