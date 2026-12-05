"""TaskManager integration for playlist discover/plan/apply (M14)."""

from __future__ import annotations

import asyncio
import hashlib
from typing import cast

import pytest

from factories.application import FakeProvider, FakeRegistry, make_entry
from factories.playlist_plans import make_pair, make_plan, make_write
from syncope.application.dto.tasks import (
    PlaylistSyncTaskContext,
    TaskEventDraft,
    TaskEventType,
    TaskId,
    TaskKind,
    TaskRecord,
    TaskState,
)
from syncope.application.errors import DeviceBusyError
from syncope.application.playlists.sync.discovery import DiscoveryReport
from syncope.application.playlists.sync.errors import PlaylistPlanStaleError, PlaylistSyncPlanConsumedError
from syncope.application.playlists.sync.executor import ApplyReport, InspectReport
from syncope.application.playlists.sync.models import PlaylistSyncStepState
from syncope.application.playlists.sync.planner import PlaylistSyncPreparation
from syncope.application.playlists.sync.ports import (
    PlaylistDiscoveryOutcome,
    PlaylistSyncApplyOutcome,
    PlaylistSyncInspectOutcome,
    PlaylistSyncPlanOutcome,
)
from syncope.application.tasks.manager import TaskManager
from syncope.db.database import Database
from syncope.domain.devices.models import DeviceId, DeviceKind


class FakePlaylistSyncService:
    def __init__(self, plan) -> None:
        self.sealed_plan = plan
        self.discover_calls = 0
        self.plan_calls = 0
        self.apply_calls = 0

    async def discover(
        self, left, right, *, save: bool, accept_unverified: bool = False, on_progress=None, is_stopping=lambda: False
    ):
        self.discover_calls += 1
        if on_progress is not None:
            from syncope.application.dto.tasks import PlaylistSyncTaskProgress

            on_progress(PlaylistSyncTaskProgress(pairs_total=0, pairs_done=0))
        return PlaylistDiscoveryOutcome(
            report=DiscoveryReport(proposals=(), saved_count=1 if save else 0, complete=True)
        )

    async def prepare(self, left, right, pair_id, *, pair_ids=None):
        return cast(PlaylistSyncPreparation, object())

    async def validate_apply(self, plan) -> None:
        return None

    async def plan(self, preparation, *, on_progress=None, is_stopping=lambda: False):
        self.plan_calls += 1
        return PlaylistSyncPlanOutcome(plan=self.sealed_plan)

    async def apply(
        self,
        plan_id,
        task_id,
        left,
        right,
        *,
        on_progress=None,
        is_stopping=lambda: False,
    ):
        self.apply_calls += 1
        return PlaylistSyncApplyOutcome(
            report=ApplyReport(outcomes=(), complete=True, failed=0, uncertain=0, requires_new_plan=False)
        )

    async def inspect(self, plan_id, left, right, *, backup_dir=None):
        return PlaylistSyncInspectOutcome(report=InspectReport(observations=()))


def entries():
    return make_entry("pc"), make_entry("phone", kind=DeviceKind.ANDROID)


def manager(database: Database, service: FakePlaylistSyncService) -> TaskManager:
    pc, phone = entries()
    registry = FakeRegistry(pc, phone)
    provider = FakeProvider()
    provider.devices["pc"] = object()
    provider.devices["phone"] = object()
    return TaskManager(
        database.unit_of_work,
        registry,
        provider,
        playlist_sync=service,
        progress_interval=0.05,
    )


async def test_discover_task_succeeds_and_records_summary(database: Database) -> None:
    service = FakePlaylistSyncService(make_plan(pairs=(), writes=()))
    manager_ = manager(database, service)
    record = await manager_.submit_playlist_discover(DeviceId("pc"), DeviceId("phone"), save=True)
    outcome = await manager_.await_result(record.task_id)
    assert outcome.record.state is TaskState.SUCCEEDED
    assert outcome.record.kind is TaskKind.PLAYLIST_DISCOVER
    assert isinstance(outcome.record.context, PlaylistSyncTaskContext)
    assert outcome.record.context.save is True
    assert service.discover_calls == 1
    async with database.unit_of_work() as uow:
        stored = await uow.playlist_sync.get_discovery_report(record.task_id)
    assert stored == DiscoveryReport(proposals=(), saved_count=1, complete=True)
    await manager_.shutdown()


async def test_plan_task_persists_the_sealed_artifact(database: Database) -> None:
    plan = make_plan(pairs=(), writes=())
    service = FakePlaylistSyncService(plan)
    manager_ = manager(database, service)
    record = await manager_.submit_playlist_sync_plan(DeviceId("pc"), DeviceId("phone"), pair_id=None)
    outcome = await manager_.await_result(record.task_id)
    assert outcome.record.state is TaskState.SUCCEEDED
    assert service.plan_calls == 1
    async with database.unit_of_work() as uow:
        stored = await uow.playlist_sync.get(plan.plan_id)
    assert stored is not None and stored.plan == plan
    await manager_.shutdown()


async def test_apply_task_claims_once_and_succeeds(database: Database) -> None:
    pair = make_pair(mode="master", leader_device_id=DeviceId("pc"))
    write = make_write(pair_id="pair-1", target=pair.left, output="#EXTM3U\nC:\\Music\\A.flac\n")
    plan = make_plan(pairs=(pair,), writes=(write,))
    service = FakePlaylistSyncService(plan)
    manager_ = manager(database, service)
    plan_record = await manager_.submit_playlist_sync_plan(DeviceId("pc"), DeviceId("phone"), pair_id=None)
    await manager_.await_result(plan_record.task_id)

    record = await manager_.submit_playlist_sync_apply(plan.plan_id)
    outcome = await manager_.await_result(record.task_id)
    assert outcome.record.state is TaskState.SUCCEEDED
    assert service.apply_calls == 1
    assert isinstance(outcome.record.context, PlaylistSyncTaskContext)
    assert outcome.record.context.plan_id == plan.plan_id
    with pytest.raises(PlaylistSyncPlanConsumedError):
        await manager_.submit_playlist_sync_apply(plan.plan_id)
    await manager_.shutdown()


async def test_inspect_does_not_create_a_task(database: Database) -> None:
    pair = make_pair(mode="master", leader_device_id=DeviceId("pc"))
    write = make_write(pair_id="pair-1", target=pair.left, output="#EXTM3U\nC:\\Music\\A.flac\n")
    plan = make_plan(pairs=(pair,), writes=(write,))
    service = FakePlaylistSyncService(plan)
    manager_ = manager(database, service)
    plan_record = await manager_.submit_playlist_sync_plan(DeviceId("pc"), DeviceId("phone"), pair_id=None)
    await manager_.await_result(plan_record.task_id)
    before = await manager_.list_tasks()
    await manager_.inspect_playlist_sync(plan.plan_id)
    after = await manager_.list_tasks()
    assert len(after.items) == len(before.items)
    await manager_.shutdown()


async def test_recovery_marks_running_playlist_apply_uncertain(database: Database) -> None:
    pair = make_pair(mode="master", leader_device_id=DeviceId("pc"))
    write = make_write(pair_id="pair-1", target=pair.left, output="#EXTM3U\nC:\\Music\\A.flac\n")
    plan = make_plan(pairs=(pair,), writes=(write,))
    service = FakePlaylistSyncService(plan)
    manager_ = manager(database, service)
    plan_record = await manager_.submit_playlist_sync_plan(DeviceId("pc"), DeviceId("phone"), pair_id=None)
    await manager_.await_result(plan_record.task_id)

    apply_id = TaskId("apply-task")
    now = plan.created_at
    record = TaskRecord(
        task_id=apply_id,
        kind=TaskKind.PLAYLIST_SYNC_APPLY,
        device_id=DeviceId("pc"),
        state=TaskState.RUNNING,
        version=1,
        created_at=now,
        updated_at=now,
        context=PlaylistSyncTaskContext(
            left_device_id=DeviceId("pc"),
            right_device_id=DeviceId("phone"),
            pair_id=None,
            plan_id=plan.plan_id,
            save=False,
        ),
    )
    async with database.unit_of_work() as uow:
        await uow.tasks.create(
            record,
            TaskEventDraft(event_type=TaskEventType.CREATED, timestamp=now, payload={}),
        )
        assert await uow.playlist_sync.claim(plan.plan_id, apply_id, 1) is True
        await uow.playlist_sync.start(plan.plan_id, 0, b"old", hashlib.sha256(b"old").hexdigest())
        await uow.commit()
    recovered = await manager_.recover()
    assert recovered
    async with database.unit_of_work() as uow:
        stored = await uow.playlist_sync.get(plan.plan_id)
        assert stored is not None
        steps = await uow.playlist_sync.list_steps(plan.plan_id)
    assert steps[0].state is PlaylistSyncStepState.UNCERTAIN
    assert steps[0].code == "playlist_executor_lost"
    await manager_.shutdown()


async def test_apply_revalidates_live_configuration_before_claiming(database: Database) -> None:
    pair = make_pair(mode="master", leader_device_id=DeviceId("pc"))
    write = make_write(pair_id="pair-1", target=pair.left, output="#EXTM3U\nC:\\Music\\A.flac\n")
    plan = make_plan(pairs=(pair,), writes=(write,))

    class StaleService(FakePlaylistSyncService):
        async def validate_apply(self, plan) -> None:
            raise PlaylistPlanStaleError("live configuration changed")

    service = StaleService(plan)
    manager_ = manager(database, service)
    plan_record = await manager_.submit_playlist_sync_plan(DeviceId("pc"), DeviceId("phone"), pair_id=None)
    await manager_.await_result(plan_record.task_id)

    with pytest.raises(PlaylistPlanStaleError):
        await manager_.submit_playlist_sync_apply(plan.plan_id)
    async with database.unit_of_work() as uow:
        stored = await uow.playlist_sync.get(plan.plan_id)
        steps = await uow.playlist_sync.list_steps(plan.plan_id)
    assert stored is not None and stored.apply_task_id is None
    assert all(step.state is PlaylistSyncStepState.PENDING for step in steps)
    assert service.apply_calls == 0
    await manager_.shutdown()


async def test_playlist_submissions_contend_with_reserved_scan_slot(database: Database) -> None:
    pair = make_pair(mode="master", leader_device_id=DeviceId("pc"))
    plan = make_plan(pairs=(pair,), writes=())
    service = FakePlaylistSyncService(plan)
    manager_ = manager(database, service)
    manager_._reserve((DeviceId("pc"),), TaskId("scan-running"))
    try:
        with pytest.raises(DeviceBusyError):
            await manager_.submit_playlist_discover(DeviceId("pc"), DeviceId("phone"), save=False)
        with pytest.raises(DeviceBusyError):
            await manager_.submit_playlist_sync_plan(DeviceId("pc"), DeviceId("phone"), pair_id=None)
    finally:
        manager_._release(TaskId("scan-running"))
    await manager_.shutdown()


async def test_cancellation_releases_queued_playlist_reservations(database: Database) -> None:
    class BlockingService(FakePlaylistSyncService):
        def __init__(self, plan) -> None:
            super().__init__(plan)
            self.started = asyncio.Event()

        async def discover(
            self,
            left,
            right,
            *,
            save: bool,
            accept_unverified: bool = False,
            on_progress=None,
            is_stopping=lambda: False,
        ):
            self.started.set()
            await asyncio.Event().wait()

    service = BlockingService(make_plan(pairs=(), writes=()))
    manager_ = manager(database, service)
    record = await manager_.submit_playlist_discover(DeviceId("pc"), DeviceId("phone"), save=True)
    await asyncio.wait_for(service.started.wait(), timeout=2)
    with pytest.raises(DeviceBusyError):
        await manager_.submit_playlist_discover(DeviceId("pc"), DeviceId("phone"), save=False)
    await manager_.request_cancellation(record.task_id)
    outcome = await manager_.await_result(record.task_id)
    assert outcome.record.state is TaskState.CANCELLED
    service.started.clear()
    replacement = await manager_.submit_playlist_discover(DeviceId("pc"), DeviceId("phone"), save=False)
    await manager_.request_cancellation(replacement.task_id)
    await manager_.await_result(replacement.task_id)
    await manager_.shutdown()
