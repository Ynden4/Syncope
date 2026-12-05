"""Recovery of unfinished tasks after the executor was lost (ADR-0026).

Runs once per executor start, after the ownership lock is acquired, in a single
transaction. Interrupted tasks are never resumed or retried automatically; a
new scan is always a new task with a new id.
"""

from __future__ import annotations

from syncope.application.dto.tasks import TaskEventDraft, TaskEventType, TaskKind, TaskRecord
from syncope.application.tasks.diagnostics import executor_lost_error
from syncope.application.tasks.ports import Clock, TaskUnitOfWorkFactory


async def recover_unfinished(uow_factory: TaskUnitOfWorkFactory, clock: Clock) -> tuple[TaskRecord, ...]:
    """Atomically move every leftover `pending`/`running` record to `interrupted`."""
    now = clock()
    recovered: list[TaskRecord] = []
    async with uow_factory() as uow:
        for record in await uow.tasks.list_unfinished():
            if record.kind is TaskKind.CATALOG_SYNC_APPLY:
                await uow.sync.recover_apply(record.task_id, "sync_executor_lost")
            elif record.kind is TaskKind.PLAYLIST_SYNC_APPLY:
                await uow.playlist_sync.recover_apply(record.task_id, "playlist_executor_lost")
            elif record.kind is TaskKind.FULL_SYNC:
                await uow.full_sync.recover(record.task_id, "full_sync_executor_lost")
            interrupted = record.interrupt(now, executor_lost_error())
            await uow.tasks.transition(
                interrupted,
                expected_state=record.state,
                expected_version=record.version,
                event=TaskEventDraft(
                    event_type=TaskEventType.INTERRUPTED,
                    timestamp=now,
                    payload={"reason": "executor_lost", "previous_state": record.state.value},
                ),
            )
            recovered.append(interrupted)
        await uow.commit()
    return tuple(recovered)
