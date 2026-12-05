"""Mapping between task journal rows and application DTOs (ADR-0026).

Timestamps are stored as naive UTC in SQLite and restored as aware UTC.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import overload

from syncope.application.dto.serialization import (
    context_from_dict,
    context_to_dict,
    error_from_dict,
    error_to_dict,
    progress_from_dict,
    progress_to_dict,
    summary_from_dict,
    summary_to_dict,
)
from syncope.application.dto.tasks import (
    TaskEvent,
    TaskEventType,
    TaskId,
    TaskKind,
    TaskRecord,
    TaskState,
)
from syncope.db.models.tasks import TaskJournalEventRow, TaskJournalRow
from syncope.domain.devices.models import DeviceId


@overload
def to_db_datetime(value: datetime) -> datetime: ...
@overload
def to_db_datetime(value: None) -> None: ...
def to_db_datetime(value: datetime | None) -> datetime | None:
    """Store an aware timestamp as naive UTC."""
    return None if value is None else value.astimezone(UTC).replace(tzinfo=None)


@overload
def from_db_datetime(value: datetime) -> datetime: ...
@overload
def from_db_datetime(value: None) -> None: ...
def from_db_datetime(value: datetime | None) -> datetime | None:
    """Restore a stored timestamp as aware UTC."""
    return None if value is None else value.replace(tzinfo=UTC)


def to_row(record: TaskRecord) -> TaskJournalRow:
    """Build a row from an immutable record."""
    return TaskJournalRow(
        task_id=record.task_id.value,
        kind=record.kind.value,
        device_id=record.device_id.value,
        state=record.state.value,
        version=record.version,
        payload_version=record.payload_version,
        created_at=to_db_datetime(record.created_at),
        started_at=to_db_datetime(record.started_at),
        finished_at=to_db_datetime(record.finished_at),
        updated_at=to_db_datetime(record.updated_at),
        context=context_to_dict(record.context),
        progress=None if record.progress is None else progress_to_dict(record.progress),
        summary=None if record.summary is None else summary_to_dict(record.summary),
        error=None if record.error is None else error_to_dict(record.error),
    )


def to_record(row: TaskJournalRow) -> TaskRecord:
    """Rebuild a record; unknown kind/version pairs are rejected by the codecs."""
    kind = TaskKind.from_stored(row.kind)
    return TaskRecord(
        task_id=TaskId(row.task_id),
        kind=kind,
        device_id=DeviceId(row.device_id),
        state=TaskState(row.state),
        version=row.version,
        payload_version=row.payload_version,
        created_at=from_db_datetime(row.created_at),
        started_at=from_db_datetime(row.started_at),
        finished_at=from_db_datetime(row.finished_at),
        updated_at=from_db_datetime(row.updated_at),
        context=context_from_dict(row.context, kind=kind),
        progress=None if row.progress is None else progress_from_dict(row.progress, kind=kind),
        summary=None if row.summary is None else summary_from_dict(row.summary, kind=kind),
        error=None if row.error is None else error_from_dict(row.error),
    )


def to_event(row: TaskJournalEventRow) -> TaskEvent:
    """Rebuild one durable event."""
    return TaskEvent(
        task_id=TaskId(row.task_id),
        sequence=row.sequence,
        timestamp=from_db_datetime(row.timestamp),
        event_type=TaskEventType(row.event_type),
        payload=dict(row.payload),
    )
