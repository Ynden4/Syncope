"""Strict SQL ledger for sealed sync plans."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from factories.devices import make_android_device, make_root, make_windows_device
from factories.paths import make_canonical, make_location
from syncope.application.catalog_sync import SyncRecoveryObservation, SyncStepState, compute_plan_fingerprint
from syncope.application.dto.tasks import TaskId
from syncope.application.errors import InvalidTaskDataError, SyncPlanStorageError, SyncStepTransitionError
from syncope.db.database import Database
from syncope.domain.sync.models import (
    FileEvidence,
    FileStructureMode,
    FrozenSyncPlan,
    ResolvedSyncScope,
    SyncAction,
    SyncActionKind,
    SyncFileDelete,
    SyncSlotScope,
    SyncTopology,
)

_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
_FP = "a" * 64


def _plan() -> FrozenSyncPlan:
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
    action = SyncAction(
        kind=SyncActionKind.COPY,
        path=make_canonical("music", "Artist/song.mp3"),
        source=make_location("pc", r"C:\Music\Artist\song.mp3"),
        target=make_location("phone", "/storage/emulated/0/Music/Artist/song.mp3"),
        expected_size=10,
        expected_modified_at=_NOW,
    )
    plan = FrozenSyncPlan(
        topology=SyncTopology.MASTER_PC,
        actions=(action,),
        conflicts=(),
        plan_id="c" * 32,
        created_at=_NOW,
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
    )
    return replace(plan, plan_fingerprint=compute_plan_fingerprint(plan))


async def _task(database: Database, task_id: str, *, kind: str, state: str = "succeeded") -> None:
    async with database.engine.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO task_journal (task_id, kind, device_id, state, version, payload_version, "
                "created_at, updated_at, context) VALUES (:task_id, :kind, 'pc', :state, 3, 1, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, '{}')"
            ),
            {"task_id": task_id, "kind": kind, "state": state},
        )


async def test_save_get_and_no_hidden_commit(database: Database) -> None:
    plan = _plan()
    await _task(database, "plan-task", kind="catalog_sync_plan")
    async with database.unit_of_work() as uow:
        await uow.sync.save(TaskId("plan-task"), plan)
        # no commit
    async with database.unit_of_work() as uow:
        assert await uow.sync.get(plan.plan_id) is None

    async with database.unit_of_work() as uow:
        await uow.sync.save(TaskId("plan-task"), plan)
        await uow.commit()
    async with database.unit_of_work() as uow:
        stored = await uow.sync.get(plan.plan_id)
        assert stored is not None
        assert stored.plan == plan
        assert stored.plan_task_id == TaskId("plan-task")
        assert stored.apply_task_id is None
        assert [step.state for step in await uow.sync.list_steps(plan.plan_id)] == [SyncStepState.PENDING]


async def test_plan_is_unusable_until_planning_task_succeeds(database: Database) -> None:
    plan = _plan()
    await _task(database, "plan-task", kind="catalog_sync_plan", state="running")
    async with database.unit_of_work() as uow:
        await uow.sync.save(TaskId("plan-task"), plan)
        await uow.commit()
    async with database.unit_of_work() as uow:
        assert await uow.sync.get(plan.plan_id) is None


async def test_claim_is_conditional_and_initializes_pending_steps(database: Database) -> None:
    plan = _plan()
    await _task(database, "plan-task", kind="catalog_sync_plan")
    await _task(database, "apply-task", kind="catalog_sync_apply", state="pending")
    async with database.unit_of_work() as uow:
        await uow.sync.save(TaskId("plan-task"), plan)
        await uow.commit()

    async with database.unit_of_work() as uow:
        assert await uow.sync.claim(plan.plan_id, TaskId("apply-task"), 1)
        assert not await uow.sync.claim(plan.plan_id, TaskId("other-apply"), 1)
        await uow.commit()

    async with database.unit_of_work() as uow:
        stored = await uow.sync.get(plan.plan_id)
        assert stored is not None and stored.apply_task_id == TaskId("apply-task")
        steps = await uow.sync.list_steps(plan.plan_id)
        assert [(step.action_index, step.state) for step in steps] == [(0, SyncStepState.PENDING)]


async def test_step_cas_and_observation(database: Database) -> None:
    plan = _plan()
    await _task(database, "plan-task", kind="catalog_sync_plan")
    await _task(database, "apply-task", kind="catalog_sync_apply", state="pending")
    async with database.unit_of_work() as uow:
        await uow.sync.save(TaskId("plan-task"), plan)
        await uow.commit()
    async with database.unit_of_work() as uow:
        await uow.sync.claim(plan.plan_id, TaskId("apply-task"), 1)
        await uow.sync.transition_step(plan.plan_id, 0, SyncStepState.PENDING, SyncStepState.RUNNING)
        await uow.sync.transition_step(plan.plan_id, 0, SyncStepState.RUNNING, SyncStepState.DONE, code="ok")
        await uow.sync.record_observation(plan.plan_id, 0, SyncRecoveryObservation.MATCHES_EXPECTED)
        await uow.commit()
    with pytest.raises(SyncStepTransitionError):
        async with database.unit_of_work() as uow:
            await uow.sync.transition_step(plan.plan_id, 0, SyncStepState.PENDING, SyncStepState.RUNNING)
    async with database.unit_of_work() as uow:
        step = (await uow.sync.list_steps(plan.plan_id))[0]
        assert step.state is SyncStepState.DONE
        assert step.code == "ok"
        assert step.observation is SyncRecoveryObservation.MATCHES_EXPECTED


async def test_corrupt_artifact_is_refused(database: Database) -> None:
    plan = _plan()
    await _task(database, "plan-task", kind="catalog_sync_plan")
    async with database.unit_of_work() as uow:
        await uow.sync.save(TaskId("plan-task"), plan)
        await uow.commit()
    async with database.engine.begin() as connection:
        await connection.execute(
            text("UPDATE sync_plans SET artifact = :artifact, artifact_sha256 = :digest WHERE plan_id = :plan_id"),
            {
                "artifact": "{}",
                "digest": hashlib.sha256(b"{}").hexdigest(),
                "plan_id": plan.plan_id,
            },
        )
    with pytest.raises(SyncPlanStorageError):
        async with database.unit_of_work() as uow:
            await uow.sync.get(plan.plan_id)


def _v2_plan() -> FrozenSyncPlan:
    plan = _plan()
    delete = SyncFileDelete(
        path=make_canonical("music", "Artist/old.mp3"),
        target=FileEvidence(
            location=make_location("phone", "/storage/emulated/0/Music/Artist/old.mp3"),
            size=7,
            modified_at=_NOW,
        ),
        leader_device_id=plan.left_device_id,
        proof="exact_locations",
    )
    changed = replace(plan, algorithm_version=3, delete_actions=(delete,), plan_fingerprint="0" * 64)
    return replace(changed, plan_fingerprint=compute_plan_fingerprint(changed))


async def test_v2_ledger_uses_copy_plus_delete_count(database: Database) -> None:
    await _task(database, "plan-task", kind="catalog_sync_plan")
    await _task(database, "apply-task", kind="catalog_sync_apply")
    plan = _v2_plan()
    async with database.unit_of_work() as uow:
        await uow.sync.save(TaskId("plan-task"), plan)
        await uow.commit()
    async with database.unit_of_work() as uow:
        stored = await uow.sync.get(plan.plan_id)
        assert stored is not None
        assert stored.ledger_action_count == 2
        steps = await uow.sync.list_steps(plan.plan_id)
        assert [step.action_index for step in steps] == [0, 1]
        with pytest.raises(InvalidTaskDataError):
            await uow.sync.claim(plan.plan_id, TaskId("apply-task"), 1)
        assert await uow.sync.claim(plan.plan_id, TaskId("apply-task"), 2) is True
        await uow.commit()
