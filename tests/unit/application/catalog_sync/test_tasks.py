"""Sync task orchestration: reservation, claim, sealed save and recovery."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import PurePosixPath

import pytest

from factories.application import FakeProvider, FakeRegistry, make_entry
from syncope.application.catalog_sync import SyncStepState, compute_plan_fingerprint
from syncope.application.dto.sync import SyncApplyOutcome, SyncPlanOutcome
from syncope.application.dto.tasks import (
    SyncTaskContext,
    SyncTaskProgress,
    TaskError,
    TaskId,
    TaskKind,
    TaskState,
)
from syncope.application.errors import (
    DeviceBusyError,
    ExecutorStateError,
    SyncPlanConsumedError,
)
from syncope.application.tasks.diagnostics import build_sync_apply_summary
from syncope.application.tasks.manager import TaskManager
from syncope.db.database import Database
from syncope.domain.devices.models import DeviceId, DeviceKind
from syncope.domain.paths.models import CanonicalPath, DeviceLocation, RelativePath
from syncope.domain.sync.models import (
    FileEvidence,
    FileStructureMode,
    FrozenSyncPlan,
    ResolvedSyncScope,
    SyncAction,
    SyncActionKind,
    SyncDeletePreview,
    SyncFileDelete,
    SyncSlotScope,
    SyncTopology,
)

_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
_FP = "a" * 64


def test_task_kind_decodes_new_and_legacy_values() -> None:
    assert TaskKind.from_stored("catalog_sync_plan") is TaskKind.CATALOG_SYNC_PLAN
    assert TaskKind.from_stored("catalog_sync_apply") is TaskKind.CATALOG_SYNC_APPLY
    assert TaskKind.from_stored("sync_plan") is TaskKind.CATALOG_SYNC_PLAN
    assert TaskKind.from_stored("sync_apply") is TaskKind.CATALOG_SYNC_APPLY
    assert TaskKind.from_stored("playlist_sync_plan") is TaskKind.PLAYLIST_SYNC_PLAN
    with pytest.raises(ValueError):
        TaskKind.from_stored("unknown_kind")


def _plan(*, with_preview: bool = False) -> FrozenSyncPlan:
    pc = make_entry("pc")
    phone = make_entry("phone", kind=DeviceKind.ANDROID)
    assert pc.device is not None and phone.device is not None
    scope = ResolvedSyncScope(
        mode="all",
        slots=(
            SyncSlotScope(
                slot="music",
                left_roots=pc.roots,
                right_roots=phone.roots,
                left_target=pc.target_root,
                right_target=phone.target_root,
            ),
        ),
    )
    action = SyncAction(
        kind=SyncActionKind.COPY,
        path=CanonicalPath("music", RelativePath(PurePosixPath("Artist/song.mp3"))),
        source=DeviceLocation(pc.device_id, r"C:\Music\Artist\song.mp3"),
        target=DeviceLocation(phone.device_id, "/storage/emulated/0/Music/Artist/song.mp3"),
        expected_size=10,
        expected_modified_at=_NOW,
    )
    previews = ()
    if with_preview:
        previews = (
            SyncDeletePreview(
                path=CanonicalPath("music", RelativePath(PurePosixPath("Only/extra.mp3"))),
                target=FileEvidence(
                    DeviceLocation(phone.device_id, "/storage/emulated/0/Music/Only/extra.mp3"),
                    4,
                    _NOW,
                ),
                leader_device_id=pc.device_id,
                proof="exact_locations",
            ),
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
        delete_previews=previews,
    )
    return replace(plan, plan_fingerprint=compute_plan_fingerprint(plan))


class _FakeSyncExecutor:
    def __init__(
        self,
        plan: FrozenSyncPlan,
        *,
        apply_outcome: SyncApplyOutcome | None = None,
        gate: asyncio.Event | None = None,
    ) -> None:
        self.plan_value = plan
        self.apply_outcome = apply_outcome or SyncApplyOutcome(completed=len(plan.actions))
        self.gate = gate
        self.prepared: list[SyncTaskContext] = []
        self.applied: list[TaskId] = []

    async def prepare(
        self,
        left,
        right,
        *,
        slot: str | None,
        pair_id: str | None,
        plan_id: str,
    ) -> SyncTaskContext:
        context = SyncTaskContext(
            left_device_id=left.device_id,
            right_device_id=right.device_id,
            topology=SyncTopology.MASTER_PC.value,
            structure_mode=FileStructureMode.PRESERVE_TREE.value,
            leader_device_id=left.device_id,
            pair_id=pair_id,
            slot=slot,
            plan_id=plan_id,
            source_fingerprint=None,
            target_fingerprint=None,
            config_fingerprint=_FP,
            algorithm_version=2,
        )
        self.prepared.append(context)
        return context

    async def plan(self, context, left, right, *, on_progress, is_stopping) -> SyncPlanOutcome:
        if self.gate is not None:
            await self.gate.wait()
        on_progress(SyncTaskProgress(actions_total=len(self.plan_value.actions)))
        return SyncPlanOutcome(plan=replace(self.plan_value, plan_id=context.plan_id))

    async def apply(self, stored, *, task_id, on_progress, is_stopping) -> SyncApplyOutcome:
        self.applied.append(task_id)
        on_progress(
            SyncTaskProgress(
                actions_total=len(stored.plan.actions),
                completed=self.apply_outcome.completed,
                failed=self.apply_outcome.failed,
                uncertain=self.apply_outcome.uncertain,
            )
        )
        return self.apply_outcome


def _manager(database: Database, sync: _FakeSyncExecutor | None) -> TaskManager:
    return TaskManager(
        database.unit_of_work,
        FakeRegistry(make_entry("pc"), make_entry("phone", kind=DeviceKind.ANDROID)),
        FakeProvider(),
        sync=sync,
        id_factory=lambda: TaskId(uuid.uuid4().hex),
    )


async def test_plan_task_saves_sealed_plan_and_reports_previews(database: Database) -> None:
    plan = _plan(with_preview=True)
    sync = _FakeSyncExecutor(plan)
    manager = _manager(database, sync)
    record = await manager.submit_sync_plan(DeviceId("pc"), DeviceId("phone"))

    assert record.state is TaskState.PENDING
    allocated = record.context.plan_id
    assert allocated != plan.plan_id
    assert record.context.source_fingerprint is None
    outcome = await manager.await_result(record.task_id)

    assert outcome.record.state is TaskState.SUCCEEDED
    assert outcome.record.summary is not None
    assert outcome.record.summary.plan_id == allocated
    assert outcome.record.summary.plan_fingerprint == plan.plan_fingerprint
    assert outcome.record.summary.delete_previews == ("music/Only/extra.mp3",)
    assert outcome.record.summary.complete is False
    assert outcome.record.complete is False
    async with database.unit_of_work() as uow:
        stored = await uow.sync.get(allocated)
        assert stored is not None and stored.plan.plan_id == allocated and stored.apply_task_id is None
    await manager.shutdown()


async def test_apply_claim_is_atomic_and_a_second_apply_is_refused(database: Database) -> None:
    plan = _plan()
    sync = _FakeSyncExecutor(plan)
    manager = _manager(database, sync)
    plan_record = await manager.submit_sync_plan(DeviceId("pc"), DeviceId("phone"))
    await manager.await_result(plan_record.task_id)

    plan_id = plan_record.context.plan_id
    apply_record = await manager.submit_sync_apply(plan_id)
    assert apply_record.kind is TaskKind.CATALOG_SYNC_APPLY
    assert apply_record.context.source_fingerprint == plan.left_fingerprint
    assert apply_record.context.target_fingerprint == plan.right_fingerprint
    outcome = await manager.await_result(apply_record.task_id)
    assert outcome.record.state is TaskState.SUCCEEDED
    assert outcome.record.summary is not None and outcome.record.summary.completed == 1
    assert sync.applied == [apply_record.task_id]

    with pytest.raises(SyncPlanConsumedError):
        await manager.submit_sync_apply(plan_id)
    async with database.unit_of_work() as uow:
        stored = await uow.sync.get(plan_id)
        assert stored is not None and stored.apply_task_id == apply_record.task_id
    await manager.shutdown()


async def test_absent_executor_refuses_apply_before_claim(database: Database) -> None:
    plan = _plan()
    sync = _FakeSyncExecutor(plan)
    manager = _manager(database, sync)
    plan_record = await manager.submit_sync_plan(DeviceId("pc"), DeviceId("phone"))
    await manager.await_result(plan_record.task_id)
    await manager.shutdown()

    no_sync = _manager(database, None)
    with pytest.raises(ExecutorStateError):
        await no_sync.submit_sync_apply(plan_record.context.plan_id)
    async with database.unit_of_work() as uow:
        stored = await uow.sync.get(plan_record.context.plan_id)
        assert stored is not None and stored.apply_task_id is None
    await no_sync.shutdown()


async def test_reservation_blocks_a_second_sync_before_pending_row(database: Database) -> None:
    plan = _plan()
    gate = asyncio.Event()
    manager = _manager(database, _FakeSyncExecutor(plan, gate=gate))
    first = await manager.submit_sync_plan(DeviceId("pc"), DeviceId("phone"))
    with pytest.raises(DeviceBusyError):
        await manager.submit_sync_plan(DeviceId("pc"), DeviceId("phone"))
    gate.set()
    await manager.await_result(first.task_id)
    await manager.shutdown()


async def test_recovery_marks_running_apply_step_uncertain(database: Database) -> None:
    plan = _plan()
    sync = _FakeSyncExecutor(plan)
    manager = _manager(database, sync)
    plan_record = await manager.submit_sync_plan(DeviceId("pc"), DeviceId("phone"))
    await manager.await_result(plan_record.task_id)
    plan_id = plan_record.context.plan_id
    apply_record = await manager.submit_sync_apply(plan_id)
    await manager.await_result(apply_record.task_id)

    # Simulate a lost executor: the step is left running and the task unfinished.
    async with database.engine.begin() as connection:
        from sqlalchemy import text

        await connection.execute(
            text("UPDATE sync_steps SET state = 'running' WHERE plan_id = :plan_id"),
            {"plan_id": plan_record.context.plan_id},
        )
        await connection.execute(
            text("UPDATE task_journal SET state = 'running' WHERE task_id = :task_id"),
            {"task_id": apply_record.task_id.value},
        )
    recovered = await manager.recover()
    assert [record.task_id for record in recovered] == [apply_record.task_id]
    async with database.unit_of_work() as uow:
        step = (await uow.sync.list_steps(plan_record.context.plan_id))[0]
        assert step.state is SyncStepState.UNCERTAIN
        assert step.code == "sync_executor_lost"
    await manager.shutdown()


async def test_failed_apply_persists_a_sync_summary(database: Database) -> None:
    plan = _plan()
    sync = _FakeSyncExecutor(
        plan,
        apply_outcome=SyncApplyOutcome(
            error=TaskError("sync_stale_plan", "observations changed"),
            requires_new_plan=True,
        ),
    )
    manager = _manager(database, sync)
    plan_record = await manager.submit_sync_plan(DeviceId("pc"), DeviceId("phone"))
    await manager.await_result(plan_record.task_id)
    apply_record = await manager.submit_sync_apply(plan_record.context.plan_id)
    outcome = await manager.await_result(apply_record.task_id)

    assert outcome.record.state is TaskState.FAILED
    assert outcome.record.error is not None and outcome.record.error.code == "sync_stale_plan"
    assert outcome.record.summary is not None
    assert outcome.record.summary.plan_id == plan_record.context.plan_id
    assert outcome.record.summary.requires_new_plan is True
    await manager.shutdown()


def test_v2_apply_summary_counts_copies_and_deletes_separately() -> None:
    plan = _plan()
    delete = SyncFileDelete(
        path=CanonicalPath("music", RelativePath(PurePosixPath("Only/extra.mp3"))),
        target=FileEvidence(
            DeviceLocation(plan.right_device_id, "/storage/emulated/0/Music/Only/extra.mp3"),
            4,
            _NOW,
        ),
        leader_device_id=plan.left_device_id,
        proof="exact_locations",
    )
    v2 = replace(plan, algorithm_version=3, delete_actions=(delete,), plan_fingerprint="0" * 64)
    v2 = replace(v2, plan_fingerprint=compute_plan_fingerprint(v2))
    summary = build_sync_apply_summary(SyncApplyOutcome(completed=2), v2, 1.0)
    assert summary.actions_total == 2
    assert summary.copies_total == 1
    assert summary.copies_completed == 1
    assert summary.deletes_total == 1
    assert summary.deletes_completed == 1
    assert summary.complete is True
