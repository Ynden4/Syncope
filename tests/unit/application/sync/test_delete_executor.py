"""Scoped proof and guarded dispatch of one sync DELETE action."""

from __future__ import annotations

import hashlib
from dataclasses import replace

import pytest

from factories.deletion import NOW, FakeDeletionDevice
from factories.devices import make_android_device, make_root, make_windows_device
from factories.paths import make_canonical, make_location
from syncope.application.sync.codec import compute_plan_fingerprint
from syncope.application.sync.delete_executor import (
    SyncDeleteExecutor,
    SyncDeleteFailedError,
    SyncDeleteUncertainError,
)
from syncope.application.sync.evidence import HashingBudget
from syncope.application.sync.ports import SyncRecoveryObservation
from syncope.domain.devices.models import DeviceKind
from syncope.domain.sync.models import (
    FileEvidence,
    FileStructureMode,
    FrozenSyncPlan,
    ResolvedSyncScope,
    SyncFileDelete,
    SyncSlotScope,
    SyncTopology,
)

_FP = "a" * 64


def _plan_and_delete():
    pc = make_windows_device(roots=(make_root(r"C:\Music", "music"),), target_root=make_root(r"C:\Music", "music"))
    phone = make_android_device(
        roots=(make_root("/storage/emulated/0/Music", "music"),),
        target_root=make_root("/storage/emulated/0/Music", "music"),
    )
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
    target_location = make_location("phone", "/storage/emulated/0/Music/Artist/old.mp3")
    data = b"old-data"
    delete = SyncFileDelete(
        path=make_canonical("music", "Artist/old.mp3"),
        target=FileEvidence(
            location=target_location, size=len(data), modified_at=NOW, sha256=hashlib.sha256(data).hexdigest()
        ),
        leader_device_id=pc.device_id,
        proof="exact_locations",
    )
    plan = FrozenSyncPlan(
        topology=SyncTopology.MASTER_PC,
        actions=(),
        conflicts=(),
        plan_id="c" * 32,
        created_at=NOW,
        left_device_id=pc.device_id,
        right_device_id=phone.device_id,
        leader_device_id=pc.device_id,
        structure_mode=FileStructureMode.PRESERVE_TREE,
        scope=scope,
        config_fingerprint=_FP,
        left_fingerprint=_FP,
        right_fingerprint=_FP,
        plan_fingerprint="0" * 64,
        observations_complete=True,
        delete_actions=(delete,),
        algorithm_version=3,
    )
    plan = replace(plan, plan_fingerprint=compute_plan_fingerprint(plan))
    pc_transport = FakeDeletionDevice("pc", DeviceKind.WINDOWS, pc.roots)
    phone_transport = FakeDeletionDevice("phone", DeviceKind.ANDROID, phone.roots)
    phone_transport.put(target_location, data, NOW)
    return plan, delete, pc, phone, pc_transport, phone_transport


async def test_exact_locations_proof_and_dispatch() -> None:
    plan, delete, pc, phone, pc_transport, phone_transport = _plan_and_delete()
    executor = SyncDeleteExecutor()
    budget = HashingBudget()
    error = await executor.precheck(delete, plan, pc, pc_transport, phone, phone_transport, budget=budget)
    assert error is None
    await executor.dispatch(delete, phone_transport)
    assert await executor.observe(delete, phone, phone_transport) is SyncRecoveryObservation.ABSENT_NOW


async def test_target_changed_is_rejected() -> None:
    plan, delete, pc, phone, pc_transport, phone_transport = _plan_and_delete()
    phone_transport.put(delete.target.location, b"changed!")
    error = await SyncDeleteExecutor().precheck(
        delete, plan, pc, pc_transport, phone, phone_transport, budget=HashingBudget()
    )
    assert error is not None and error.code == "sync_delete_target_changed"


async def test_exact_proof_finds_same_file_in_leader_root() -> None:
    plan, delete, pc, phone, pc_transport, phone_transport = _plan_and_delete()
    pc_transport.put(make_location("pc", r"C:\Music\Artist\old.mp3"), b"leader")
    error = await SyncDeleteExecutor().precheck(
        delete, plan, pc, pc_transport, phone, phone_transport, budget=HashingBudget()
    )
    assert error is not None and error.code == "sync_delete_absence_unproven"


async def test_recursive_names_rejects_same_basename() -> None:
    plan, delete, pc, phone, pc_transport, phone_transport = _plan_and_delete()
    from dataclasses import replace as dc_replace

    recursive = dc_replace(delete, proof="recursive_names")
    plan = dc_replace(
        plan,
        structure_mode=FileStructureMode.FLAT,
        delete_actions=(recursive,),
    )
    pc_transport.put(make_location("pc", r"C:\Music\Other\OLD.MP3"), b"leader")
    error = await SyncDeleteExecutor().precheck(
        recursive, plan, pc, pc_transport, phone, phone_transport, budget=HashingBudget()
    )
    assert error is not None and error.code == "sync_delete_absence_unproven"


async def test_dispatch_failure_classification() -> None:
    _plan, delete, _pc, _phone, _pc_transport, phone_transport = _plan_and_delete()
    executor = SyncDeleteExecutor()
    phone_transport.remove_error = ValueError("precondition mismatch")
    with pytest.raises(SyncDeleteFailedError):
        await executor.dispatch(delete, phone_transport)
    phone_transport.remove_error = RuntimeError("connection reset")
    with pytest.raises(SyncDeleteUncertainError):
        await executor.dispatch(delete, phone_transport)
