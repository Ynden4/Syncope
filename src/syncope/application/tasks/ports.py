"""Journal ports consumed by the task manager (ADR-0026).

The SQL implementation lives in `syncope.db` and depends on these contracts,
not the other way round. No ORM or application types are added to the domain
for the sake of the pre-existing track/playlist unit of work.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Protocol, Self

from syncope.application.dto.tasks import (
    CatalogTaskProgress,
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
)
from syncope.application.playlists.sync.models import PlaylistSyncRepositoryProtocol
from syncope.application.playlists.sync.ports import PlaylistDiscoveryRepositoryProtocol
from syncope.application.sync.ports import SyncPlanRepositoryProtocol
from syncope.domain.devices.models import DeviceId


class TaskJournalProtocol(Protocol):
    """Durable task journal. Repositories never commit; the unit of work does."""

    async def create(self, record: TaskRecord, event: TaskEventDraft) -> None:
        """Insert a `pending` record and its creation event in one transaction."""
        ...

    async def get(self, task_id: TaskId) -> TaskRecord:
        """Read one record; raises `TaskNotFoundError`."""
        ...

    async def list_page(
        self,
        *,
        state: TaskState | None,
        limit: int,
        cursor: TaskCursor | None,
        device_id: DeviceId | None = None,
    ) -> TaskPage:
        """Newest-first deterministic pagination with a task-id tie-break."""
        ...

    async def transition(
        self,
        record: TaskRecord,
        *,
        expected_state: TaskState,
        expected_version: int,
        event: TaskEventDraft,
    ) -> None:
        """Conditionally replace a record and append its event atomically.

        Raises `TaskVersionConflictError` when state/version no longer match.
        The record carries the final progress, so the terminal flush is part
        of the same transaction as the state change.
        """
        ...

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
        ),
        now: datetime,
    ) -> bool:
        """Store intermediate progress only while the task is running."""
        ...

    async def append_event(self, task_id: TaskId, event: TaskEventDraft) -> bool:
        """Append a standalone event (e.g. a cancellation request)."""
        ...

    async def list_unfinished(self) -> tuple[TaskRecord, ...]:
        """All `pending`/`running` records, oldest first."""
        ...

    async def list_events(
        self,
        task_id: TaskId,
        *,
        limit: int,
        after_sequence: int = 0,
    ) -> tuple[TaskEvent, ...]:
        """Ordered durable events of one task."""
        ...

    async def latest_for_device(
        self,
        device_id: DeviceId,
        *,
        kind: TaskKind | None = TaskKind.DEVICE_SCAN,
    ) -> TaskRecord | None:
        """Newest task of a device, filtered by kind. No link to the current registry."""
        ...

    async def latest(self, kind: TaskKind) -> TaskRecord | None:
        """Newest record of one task kind across all devices."""
        ...


class TaskUnitOfWorkProtocol(Protocol):
    """One short transaction; external I/O never happens inside it."""

    tasks: TaskJournalProtocol
    sync: SyncPlanRepositoryProtocol
    playlist_sync: PlaylistSyncRepositoryProtocol
    playlist_discovery: PlaylistDiscoveryRepositoryProtocol

    async def __aenter__(self) -> Self: ...

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


type TaskUnitOfWorkFactory = Callable[[], TaskUnitOfWorkProtocol]
type Clock = Callable[[], datetime]
type TaskIdFactory = Callable[[], TaskId]
