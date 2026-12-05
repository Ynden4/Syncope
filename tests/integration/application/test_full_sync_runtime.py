"""Runtime composition and migration wiring for full sync."""

from __future__ import annotations


class _Lease:
    def __init__(self, device: object) -> None:
        self.device = device

    async def aclose(self) -> None:
        return None


class _Provider:
    def __init__(self, entries: dict) -> None:
        self.entries = entries

    def unavailable_reason(self, entry: object) -> None:
        return None

    async def acquire(self, entry: object) -> _Lease:
        return _Lease(entry.device)


class _Registry:
    def __init__(self, entries: dict) -> None:
        self.entries = entries

    def get(self, device_id):
        return self.entries[device_id.value]


class _SyncExecutor:
    async def execute(self, plan, *, task_id, **kwargs):
        from syncope.application.catalog_sync.executor import SyncExecutionResult

        del plan, task_id, kwargs
        return SyncExecutionResult(plan_id="a" * 32, steps=(), completed=0)


class _PlaylistService:
    async def prepare(self, left, right, pair_id):
        del left, right, pair_id
        raise AssertionError("live scope validation is overridden")


class _Reads:
    pass


class _Service:
    pass


async def _seed(database, plan) -> None:
    from sqlalchemy import text

    from syncope.application.dto.tasks import TaskId

    task_id = TaskId(plan.plan_id)
    async with database.engine.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO task_journal (task_id, kind, device_id, state, version, payload_version, "
                "created_at, updated_at, context) VALUES (:task_id, 'full_sync', 'pc', 'pending', 1, 1, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, '{}')"
            ),
            {"task_id": task_id.value},
        )
    async with database.unit_of_work() as uow:
        await uow.sync.save(task_id, plan.catalog_plan)
        await uow.playlist_sync.save(task_id, plan.playlist_plan)
        assert await uow.sync.claim_for_full_sync(
            plan.catalog_plan.plan_id, task_id, plan.catalog_plan.ledger_action_count
        )
        assert await uow.playlist_sync.claim_for_full_sync(
            plan.playlist_plan.plan_id, task_id, len(plan.playlist_plan.writes)
        )
        await uow.full_sync.create(task_id, plan)
        await uow.commit()


async def test_full_sync_service_completes_the_ledger(database) -> None:
    from types import SimpleNamespace

    from factories.full_sync_plans import make_full_sync_plan
    from syncope.application.dto.tasks import FullSyncTaskContext, TaskId
    from syncope.application.full_sync.service import FullSyncTaskService

    plan = make_full_sync_plan(plan_id="a" * 32)
    await _seed(database, plan)
    entries = {
        "pc": SimpleNamespace(device_id=plan.left_device_id, device=SimpleNamespace(kind="windows")),
        "phone": SimpleNamespace(device_id=plan.right_device_id, device=SimpleNamespace(kind="android")),
    }

    class Service(FullSyncTaskService):
        async def _validate_live_scope(self, plan, left, right, context):
            del plan, left, right, context

    service = Service(
        _Registry(entries),
        _Provider(entries),
        database.unit_of_work,
        None,  # type: ignore[arg-type]
        _SyncExecutor(),  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        _Reads(),  # type: ignore[arg-type]
        None,
        None,
    )
    context = FullSyncTaskContext(
        left_device_id=plan.left_device_id,
        right_device_id=plan.right_device_id,
        plan_id=plan.plan_id,
        catalog_plan_id=plan.catalog_plan.plan_id,
        playlist_plan_id=plan.playlist_plan.plan_id,
        topology=plan.topology.value,
        scope_policy=plan.scope_policy.value,
    )
    progress: list[object] = []
    outcome = await service.execute(
        TaskId(plan.plan_id),
        context,
        on_progress=progress.append,
        is_stopping=lambda: False,
    )
    assert outcome.error is None
    assert outcome.summary.complete is True
    async with database.unit_of_work() as uow:
        stored = await uow.full_sync.get(TaskId(plan.plan_id))
    assert stored is not None
    assert stored.state == "succeeded"
    assert all(action.state.value == "done" for action in stored.actions)
