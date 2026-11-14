"""SQL task journal repository against a real SQLite database."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from factories.application import make_entry, make_record
from syncope.application.dto.tasks import (
    TaskEventDraft,
    TaskEventType,
    TaskId,
    TaskProgress,
    TaskState,
    TaskSummary,
)
from syncope.application.errors import InvalidTaskTransitionError, TaskNotFoundError, TaskVersionConflictError
from syncope.db.database import Database
from syncope.domain.devices.models import DeviceId


def _entry():
    return make_entry()


async def _create(database: Database, record) -> None:
    async with database.unit_of_work() as uow:
        await uow.tasks.create(
            record, TaskEventDraft(event_type=TaskEventType.CREATED, timestamp=record.created_at, payload={})
        )
        await uow.commit()


async def test_create_get_and_events(database: Database) -> None:
    record = make_record(_entry(), "task-1")
    async with database.unit_of_work() as uow:
        await uow.tasks.create(
            record, TaskEventDraft(event_type=TaskEventType.CREATED, timestamp=record.created_at, payload={"a": 1})
        )
        await uow.commit()
    async with database.unit_of_work() as uow:
        loaded = await uow.tasks.get(TaskId("task-1"))
        assert loaded == record
        assert loaded.created_at.utcoffset() is not None
        events = await uow.tasks.list_events(TaskId("task-1"), limit=10)
        assert [event.sequence for event in events] == [1]
        assert events[0].payload == {"a": 1}


async def test_rollback_discards_state_and_event(database: Database) -> None:
    record = make_record(_entry(), "task-rollback")
    async with database.unit_of_work() as uow:
        await uow.tasks.create(
            record, TaskEventDraft(event_type=TaskEventType.CREATED, timestamp=record.created_at, payload={})
        )
        # no commit
    with pytest.raises(TaskNotFoundError):
        async with database.unit_of_work() as uow:
            await uow.tasks.get(TaskId("task-rollback"))


async def test_transition_conflict_and_terminal_protection(database: Database) -> None:
    record = make_record(_entry(), "task-2")
    await _create(database, record)
    running = record.start(datetime.now(UTC))
    async with database.unit_of_work() as uow:
        await uow.tasks.transition(
            running,
            expected_state=TaskState.PENDING,
            expected_version=1,
            event=TaskEventDraft(event_type=TaskEventType.STARTED, timestamp=running.updated_at, payload={}),
        )
        await uow.commit()
    with pytest.raises(TaskVersionConflictError):
        async with database.unit_of_work() as uow:
            await uow.tasks.transition(
                running,
                expected_state=TaskState.PENDING,
                expected_version=1,
                event=TaskEventDraft(event_type=TaskEventType.STARTED, timestamp=running.updated_at, payload={}),
            )
            await uow.commit()
    summary = TaskSummary(directories=1, files=2, issues=0, complete=True, duration_seconds=0.5)
    done = running.succeed(datetime.now(UTC), summary)
    async with database.unit_of_work() as uow:
        await uow.tasks.transition(
            done,
            expected_state=TaskState.RUNNING,
            expected_version=2,
            event=TaskEventDraft(event_type=TaskEventType.SUCCEEDED, timestamp=done.updated_at, payload={}),
        )
        await uow.commit()
    async with database.unit_of_work() as uow:
        loaded = await uow.tasks.get(TaskId("task-2"))
        assert loaded.state is TaskState.SUCCEEDED and loaded.summary == summary
        assert [event.sequence for event in await uow.tasks.list_events(TaskId("task-2"), limit=10)] == [1, 2, 3]
    with pytest.raises(InvalidTaskTransitionError):
        async with database.unit_of_work() as uow:
            await uow.tasks.transition(
                running,
                expected_state=TaskState.SUCCEEDED,
                expected_version=done.version,
                event=TaskEventDraft(event_type=TaskEventType.STARTED, timestamp=running.updated_at, payload={}),
            )
            await uow.commit()
    async with database.unit_of_work() as uow:
        assert await uow.tasks.get(done.task_id) == done
        assert len(await uow.tasks.list_events(done.task_id, limit=10)) == 3


async def test_transition_rollback_keeps_previous_state_and_events(database: Database) -> None:
    record = make_record(_entry(), "transition-rollback")
    await _create(database, record)
    running = record.start(datetime.now(UTC))
    async with database.unit_of_work() as uow:
        await uow.tasks.transition(
            running,
            expected_state=record.state,
            expected_version=record.version,
            event=TaskEventDraft(event_type=TaskEventType.STARTED, timestamp=running.updated_at, payload={}),
        )
        await uow.rollback()
    async with database.unit_of_work() as uow:
        assert await uow.tasks.get(record.task_id) == record
        assert [item.event_type for item in await uow.tasks.list_events(record.task_id, limit=10)] == [
            TaskEventType.CREATED
        ]


async def test_progress_only_for_running(database: Database) -> None:
    record = make_record(_entry(), "task-3")
    await _create(database, record)
    async with database.unit_of_work() as uow:
        assert await uow.tasks.write_progress(TaskId("task-3"), TaskProgress(files=5), datetime.now(UTC)) is False
    running = record.start(datetime.now(UTC))
    async with database.unit_of_work() as uow:
        await uow.tasks.transition(
            running,
            expected_state=TaskState.PENDING,
            expected_version=1,
            event=TaskEventDraft(event_type=TaskEventType.STARTED, timestamp=running.updated_at, payload={}),
        )
        await uow.commit()
    async with database.unit_of_work() as uow:
        assert await uow.tasks.write_progress(TaskId("task-3"), TaskProgress(files=5), datetime.now(UTC)) is True
        await uow.commit()
    async with database.unit_of_work() as uow:
        loaded = await uow.tasks.get(TaskId("task-3"))
        assert loaded.progress is not None and loaded.progress.files == 5
        assert loaded.version == running.version


async def test_stable_keyset_pagination(database: Database) -> None:
    base = datetime(2026, 1, 1, tzinfo=UTC)
    entry = _entry()
    for index in range(5):
        await _create(database, make_record(entry, f"page-{index}", created_at=base + timedelta(seconds=index)))
    async with database.unit_of_work() as uow:
        first = await uow.tasks.list_page(state=None, limit=2, cursor=None)
        assert [item.task_id.value for item in first.items] == ["page-4", "page-3"]
        assert first.next_cursor is not None
        second = await uow.tasks.list_page(state=None, limit=2, cursor=first.next_cursor)
        assert [item.task_id.value for item in second.items] == ["page-2", "page-1"]
        third = await uow.tasks.list_page(state=None, limit=2, cursor=second.next_cursor)
        assert [item.task_id.value for item in third.items] == ["page-0"]
        assert third.next_cursor is None


async def test_tied_timestamp_pagination_and_state_filter(database: Database) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    entry = _entry()
    for task_id in ("tie-a", "tie-b", "tie-c"):
        await _create(database, make_record(entry, task_id, created_at=now))
    await _create(database, make_record(entry, "terminal", created_at=now).cancel(now))
    async with database.unit_of_work() as uow:
        first = await uow.tasks.list_page(state=TaskState.PENDING, limit=2, cursor=None)
        assert [item.task_id.value for item in first.items] == ["tie-c", "tie-b"]
        assert first.next_cursor is not None
        second = await uow.tasks.list_page(state=TaskState.PENDING, limit=2, cursor=first.next_cursor)
        assert [item.task_id.value for item in second.items] == ["tie-a"]
        assert second.next_cursor is None


async def test_matching_state_but_stale_version_rejected(database: Database) -> None:
    record = make_record(_entry(), "stale-version")
    await _create(database, record)
    running = record.start(datetime.now(UTC))
    with pytest.raises(TaskVersionConflictError):
        async with database.unit_of_work() as uow:
            await uow.tasks.transition(
                replace(running, version=3),
                expected_state=TaskState.PENDING,
                expected_version=2,
                event=TaskEventDraft(event_type=TaskEventType.STARTED, timestamp=running.updated_at, payload={}),
            )
            await uow.commit()
    async with database.unit_of_work() as uow:
        assert await uow.tasks.get(record.task_id) == record
        assert len(await uow.tasks.list_events(record.task_id, limit=10)) == 1


async def test_unfinished_and_latest_for_device(database: Database) -> None:
    entry = _entry()
    now = datetime.now(UTC)
    pending = make_record(entry, "unfinished", created_at=now)
    done = make_record(entry, "finished", created_at=now - timedelta(seconds=5)).cancel(now)
    await _create(database, pending)
    await _create(database, done)
    async with database.unit_of_work() as uow:
        unfinished = await uow.tasks.list_unfinished()
        assert [item.task_id.value for item in unfinished] == ["unfinished"]
        latest = await uow.tasks.latest_for_device(DeviceId("pc"))
        assert latest is not None and latest.task_id.value == "unfinished"
        assert await uow.tasks.latest_for_device(DeviceId("other")) is None
