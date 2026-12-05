"""SQL implementation of the application task journal port (ADR-0026).

The repository never commits. A conditional state transition and its event are
written in the same transaction, and the event sequence is derived inside that
transaction; callers serialize writes per task (the task manager does).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from syncope.application.dto.serialization import error_to_dict, progress_to_dict, summary_to_dict
from syncope.application.dto.tasks import (
    MAX_PAGE_SIZE,
    CatalogTaskProgress,
    FullSyncTaskProgress,
    MatchingTaskProgress,
    PlaylistSyncTaskProgress,
    PlaylistTaskProgress,
    SyncTaskProgress,
    TaskCursor,
    TaskEvent,
    TaskEventDraft,
    TaskId,
    TaskKind,
    TaskPage,
    TaskProgress,
    TaskRecord,
    TaskState,
    ensure_transition,
)
from syncope.application.errors import (
    InvalidCursorError,
    InvalidTaskDataError,
    TaskNotFoundError,
    TaskVersionConflictError,
)
from syncope.db.mappers.tasks import to_db_datetime, to_event, to_record, to_row
from syncope.db.models.tasks import TaskJournalEventRow, TaskJournalRow
from syncope.domain.devices.models import DeviceId


class SqlTaskJournalRepository:
    """Journal repository over the unit-of-work session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, record: TaskRecord, event: TaskEventDraft) -> None:
        """Insert the pending record and its creation event."""
        self._session.add(to_row(record))
        await self._session.flush()
        self._session.add(
            TaskJournalEventRow(
                task_id=record.task_id.value,
                sequence=1,
                timestamp=to_db_datetime(event.timestamp),
                event_type=event.event_type.value,
                payload=dict(event.payload),
            )
        )
        await self._session.flush()

    async def get(self, task_id: TaskId) -> TaskRecord:
        """Read one record or raise `TaskNotFoundError`."""
        row = await self._session.get(TaskJournalRow, task_id.value)
        if row is None:
            raise TaskNotFoundError(f"unknown task id: {task_id.value}")
        return to_record(row)

    async def list_page(
        self,
        *,
        state: TaskState | None,
        limit: int,
        cursor: TaskCursor | None,
        device_id: DeviceId | None = None,
    ) -> TaskPage:
        """Newest-first keyset pagination ordered by `(created_at, task_id)`."""
        if not 1 <= limit <= MAX_PAGE_SIZE:
            raise InvalidCursorError(f"limit must be between 1 and {MAX_PAGE_SIZE}")
        query = select(TaskJournalRow)
        if state is not None:
            query = query.where(TaskJournalRow.state == state.value)
        if device_id is not None:
            query = query.where(TaskJournalRow.device_id == device_id.value)
        if cursor is not None:
            created = to_db_datetime(cursor.created_at)
            query = query.where(
                (TaskJournalRow.created_at < created)
                | ((TaskJournalRow.created_at == created) & (TaskJournalRow.task_id < cursor.task_id.value))
            )
        query = query.order_by(TaskJournalRow.created_at.desc(), TaskJournalRow.task_id.desc()).limit(limit + 1)
        rows = list((await self._session.execute(query)).scalars())
        items = tuple(to_record(row) for row in rows[:limit])
        next_cursor = None
        if len(rows) > limit and items:
            last = items[-1]
            next_cursor = TaskCursor(created_at=last.created_at, task_id=last.task_id)
        return TaskPage(items=items, next_cursor=next_cursor)

    async def transition(
        self,
        record: TaskRecord,
        *,
        expected_state: TaskState,
        expected_version: int,
        event: TaskEventDraft,
    ) -> None:
        """Conditionally replace the row and append the matching event."""
        ensure_transition(expected_state, record.state)
        if record.version != expected_version + 1:
            raise InvalidTaskDataError("a state transition must increment the task version exactly once")
        result = await self._session.execute(
            update(TaskJournalRow)
            .where(
                TaskJournalRow.task_id == record.task_id.value,
                TaskJournalRow.state == expected_state.value,
                TaskJournalRow.version == expected_version,
            )
            .values(
                state=record.state.value,
                version=record.version,
                started_at=to_db_datetime(record.started_at),
                finished_at=to_db_datetime(record.finished_at),
                updated_at=to_db_datetime(record.updated_at),
                progress=None if record.progress is None else progress_to_dict(record.progress),
                summary=None if record.summary is None else summary_to_dict(record.summary),
                error=None if record.error is None else error_to_dict(record.error),
            )
            .returning(TaskJournalRow.task_id)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            raise TaskVersionConflictError(f"task {record.task_id.value} no longer matches the expected state/version")
        await self._append(record.task_id, event)
        await self._session.flush()

    async def write_progress(
        self,
        task_id: TaskId,
        progress: (
            TaskProgress
            | CatalogTaskProgress
            | PlaylistTaskProgress
            | MatchingTaskProgress
            | SyncTaskProgress
            | PlaylistSyncTaskProgress
            | FullSyncTaskProgress
        ),
        now: datetime,
    ) -> bool:
        """Update counters only for a running task; returns whether a row changed."""
        result = await self._session.execute(
            update(TaskJournalRow)
            .where(TaskJournalRow.task_id == task_id.value, TaskJournalRow.state == TaskState.RUNNING.value)
            .values(progress=progress_to_dict(progress), updated_at=to_db_datetime(now))
            .returning(TaskJournalRow.task_id)
            .execution_options(synchronize_session=False)
        )
        return result.scalar_one_or_none() is not None

    async def append_event(self, task_id: TaskId, event: TaskEventDraft) -> bool:
        """Append a standalone event; returns `False` for a terminal task."""
        row = await self._session.get(TaskJournalRow, task_id.value)
        if row is None:
            raise TaskNotFoundError(f"unknown task id: {task_id.value}")
        if TaskState(row.state).terminal:
            return False
        await self._append(task_id, event)
        await self._session.flush()
        return True

    async def list_unfinished(self) -> tuple[TaskRecord, ...]:
        """All pending/running records, oldest first."""
        query = (
            select(TaskJournalRow)
            .where(TaskJournalRow.state.in_([TaskState.PENDING.value, TaskState.RUNNING.value]))
            .order_by(TaskJournalRow.created_at, TaskJournalRow.task_id)
        )
        rows = (await self._session.execute(query)).scalars()
        return tuple(to_record(row) for row in rows)

    async def list_events(
        self,
        task_id: TaskId,
        *,
        limit: int,
        after_sequence: int = 0,
    ) -> tuple[TaskEvent, ...]:
        """Ordered events of one task after `after_sequence`."""
        if not 1 <= limit <= MAX_PAGE_SIZE:
            raise InvalidCursorError(f"limit must be between 1 and {MAX_PAGE_SIZE}")
        if after_sequence < 0:
            raise InvalidCursorError("after_sequence must not be negative")
        await self.get(task_id)
        query = (
            select(TaskJournalEventRow)
            .where(TaskJournalEventRow.task_id == task_id.value, TaskJournalEventRow.sequence > after_sequence)
            .order_by(TaskJournalEventRow.sequence)
            .limit(limit)
        )
        rows = (await self._session.execute(query)).scalars()
        return tuple(to_event(row) for row in rows)

    async def latest_for_device(
        self,
        device_id: DeviceId,
        *,
        kind: TaskKind | None = TaskKind.DEVICE_SCAN,
    ) -> TaskRecord | None:
        """Newest scan record of a device id, filtered by task kind."""
        query = select(TaskJournalRow).where(TaskJournalRow.device_id == device_id.value)
        if kind is not None:
            query = query.where(TaskJournalRow.kind == kind.value)
        query = query.order_by(TaskJournalRow.created_at.desc(), TaskJournalRow.task_id.desc()).limit(1)
        row = (await self._session.execute(query)).scalars().first()
        return None if row is None else to_record(row)

    async def latest(self, kind: TaskKind) -> TaskRecord | None:
        """Newest record of one task kind across all devices."""
        query = (
            select(TaskJournalRow)
            .where(TaskJournalRow.kind == kind.value)
            .order_by(TaskJournalRow.created_at.desc(), TaskJournalRow.task_id.desc())
            .limit(1)
        )
        row = (await self._session.execute(query)).scalars().first()
        return None if row is None else to_record(row)

    async def _append(self, task_id: TaskId, event: TaskEventDraft) -> None:
        result = await self._session.execute(
            select(func.max(TaskJournalEventRow.sequence)).where(TaskJournalEventRow.task_id == task_id.value)
        )
        sequence = (result.scalar_one() or 0) + 1
        self._session.add(
            TaskJournalEventRow(
                task_id=task_id.value,
                sequence=sequence,
                timestamp=to_db_datetime(event.timestamp),
                event_type=event.event_type.value,
                payload=dict(event.payload),
            )
        )
