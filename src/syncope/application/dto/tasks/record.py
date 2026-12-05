"""Durable task record aggregating every kind-specific context, progress and summary."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from syncope.application.dto.tasks.base import (
    PAYLOAD_VERSION,
    TaskContext,
    TaskError,
    TaskId,
    TaskKind,
    TaskProgress,
    TaskState,
    TaskSummary,
    ensure_transition,
    ensure_utc,
)
from syncope.application.dto.tasks.catalog import (
    CatalogTaskContext,
    CatalogTaskProgress,
    CatalogTaskSummary,
)
from syncope.application.dto.tasks.full_sync import (
    FullSyncTaskContext,
    FullSyncTaskProgress,
    FullSyncTaskSummary,
)
from syncope.application.dto.tasks.matching import (
    MatchingTaskContext,
    MatchingTaskProgress,
    MatchingTaskSummary,
)
from syncope.application.dto.tasks.playlist import (
    PlaylistTaskContext,
    PlaylistTaskProgress,
    PlaylistTaskSummary,
)
from syncope.application.dto.tasks.playlist_sync import (
    PlaylistSyncTaskContext,
    PlaylistSyncTaskProgress,
    PlaylistSyncTaskSummary,
)
from syncope.application.dto.tasks.sync import SyncTaskContext, SyncTaskProgress, SyncTaskSummary
from syncope.application.errors import InvalidTaskDataError
from syncope.domain.devices.models import DeviceId


@dataclass(frozen=True, slots=True)
class TaskRecord:
    """Current durable state of one task."""

    task_id: TaskId
    kind: TaskKind
    device_id: DeviceId
    state: TaskState
    version: int
    created_at: datetime
    updated_at: datetime
    context: (
        TaskContext
        | CatalogTaskContext
        | PlaylistTaskContext
        | MatchingTaskContext
        | SyncTaskContext
        | PlaylistSyncTaskContext
        | FullSyncTaskContext
    )
    started_at: datetime | None = None
    finished_at: datetime | None = None
    progress: (
        TaskProgress
        | CatalogTaskProgress
        | PlaylistTaskProgress
        | MatchingTaskProgress
        | SyncTaskProgress
        | PlaylistSyncTaskProgress
        | FullSyncTaskProgress
        | None
    ) = None
    summary: (
        TaskSummary
        | CatalogTaskSummary
        | PlaylistTaskSummary
        | MatchingTaskSummary
        | SyncTaskSummary
        | PlaylistSyncTaskSummary
        | FullSyncTaskSummary
        | None
    ) = None
    error: TaskError | None = None
    payload_version: int = PAYLOAD_VERSION

    def __post_init__(self) -> None:
        if type(self.version) is not int or self.version < 1:
            raise InvalidTaskDataError("task version must be a positive integer")
        if type(self.payload_version) is not int or self.payload_version != self.kind.payload_version:
            raise InvalidTaskDataError("unsupported task payload version for this task kind")
        if self.kind is TaskKind.CATALOG_SCAN:
            if not isinstance(self.context, CatalogTaskContext):
                raise InvalidTaskDataError("catalog tasks require a catalog context")
            if self.progress is not None and not isinstance(self.progress, CatalogTaskProgress):
                raise InvalidTaskDataError("catalog tasks require catalog progress")
            if self.summary is not None and not isinstance(self.summary, CatalogTaskSummary):
                raise InvalidTaskDataError("catalog tasks require a catalog summary")
        elif self.kind is TaskKind.PLAYLIST_SCAN:
            if not isinstance(self.context, PlaylistTaskContext):
                raise InvalidTaskDataError("playlist tasks require a playlist context")
            if self.progress is not None and not isinstance(self.progress, PlaylistTaskProgress):
                raise InvalidTaskDataError("playlist tasks require playlist progress")
            if self.summary is not None and not isinstance(self.summary, PlaylistTaskSummary):
                raise InvalidTaskDataError("playlist tasks require a playlist summary")
        elif self.kind is TaskKind.MATCHING:
            if not isinstance(self.context, MatchingTaskContext):
                raise InvalidTaskDataError("matching tasks require a matching context")
            if self.progress is not None and not isinstance(self.progress, MatchingTaskProgress):
                raise InvalidTaskDataError("matching tasks require matching progress")
            if self.summary is not None and not isinstance(self.summary, MatchingTaskSummary):
                raise InvalidTaskDataError("matching tasks require a matching summary")
        elif self.kind in (TaskKind.PLAYLIST_DISCOVER, TaskKind.PLAYLIST_SYNC_PLAN, TaskKind.PLAYLIST_SYNC_APPLY):
            if not isinstance(self.context, PlaylistSyncTaskContext):
                raise InvalidTaskDataError("playlist sync tasks require a playlist sync context")
            if self.progress is not None and not isinstance(self.progress, PlaylistSyncTaskProgress):
                raise InvalidTaskDataError("playlist sync tasks require sync progress")
            if self.summary is not None and not isinstance(self.summary, PlaylistSyncTaskSummary):
                raise InvalidTaskDataError("playlist sync tasks require a sync summary")
            if self.kind is TaskKind.PLAYLIST_DISCOVER:
                if self.context.plan_id is not None:
                    raise InvalidTaskDataError("playlist discovery tasks must not carry a plan id")
            elif self.kind is TaskKind.PLAYLIST_SYNC_PLAN:
                if self.context.save or self.context.plan_id is not None:
                    raise InvalidTaskDataError("playlist planning tasks require save=false and no plan id")
            elif self.context.save or self.context.plan_id is None:
                raise InvalidTaskDataError("playlist apply tasks require save=false and a plan id")
        elif self.kind is TaskKind.FULL_SYNC:
            if not isinstance(self.context, FullSyncTaskContext):
                raise InvalidTaskDataError("full-sync tasks require a full-sync context")
            if self.progress is not None and not isinstance(self.progress, FullSyncTaskProgress):
                raise InvalidTaskDataError("full-sync tasks require full-sync progress")
            if self.summary is not None and not isinstance(self.summary, FullSyncTaskSummary):
                raise InvalidTaskDataError("full-sync tasks require a full-sync summary")
        elif self.kind in (TaskKind.CATALOG_SYNC_PLAN, TaskKind.CATALOG_SYNC_APPLY):
            if not isinstance(self.context, SyncTaskContext):
                raise InvalidTaskDataError("sync tasks require a sync context")
            if self.progress is not None and not isinstance(self.progress, SyncTaskProgress):
                raise InvalidTaskDataError("sync tasks require sync progress")
            if self.summary is not None and not isinstance(self.summary, SyncTaskSummary):
                raise InvalidTaskDataError("sync tasks require sync summary")
            if self.kind is TaskKind.CATALOG_SYNC_APPLY and (
                self.context.source_fingerprint is None or self.context.target_fingerprint is None
            ):
                raise InvalidTaskDataError("sync apply tasks require both sealed side fingerprints")
        else:
            if not isinstance(self.context, TaskContext):
                raise InvalidTaskDataError("device scans require a scan context")
            if self.progress is not None and not isinstance(self.progress, TaskProgress):
                raise InvalidTaskDataError("device scans require scan progress")
            if self.summary is not None and not isinstance(self.summary, TaskSummary):
                raise InvalidTaskDataError("device scans require a scan summary")
        object.__setattr__(self, "created_at", ensure_utc(self.created_at, "created_at"))
        object.__setattr__(self, "updated_at", ensure_utc(self.updated_at, "updated_at"))
        if self.started_at is not None:
            object.__setattr__(self, "started_at", ensure_utc(self.started_at, "started_at"))
        if self.finished_at is not None:
            object.__setattr__(self, "finished_at", ensure_utc(self.finished_at, "finished_at"))

    @property
    def complete(self) -> bool | None:
        """Completeness of the observation; `None` until a result exists."""
        return None if self.summary is None else self.summary.complete

    def _next(self, state: TaskState, now: datetime, **changes: Any) -> TaskRecord:
        ensure_transition(self.state, state)
        return replace(self, state=state, version=self.version + 1, updated_at=now, **changes)

    def start(self, now: datetime) -> TaskRecord:
        """`pending -> running`."""
        return self._next(TaskState.RUNNING, now, started_at=now)

    def succeed(
        self,
        now: datetime,
        summary: (
            TaskSummary
            | CatalogTaskSummary
            | PlaylistTaskSummary
            | MatchingTaskSummary
            | SyncTaskSummary
            | PlaylistSyncTaskSummary
            | FullSyncTaskSummary
        ),
    ) -> TaskRecord:
        """`running -> succeeded` with the final summary."""
        return self._next(TaskState.SUCCEEDED, now, finished_at=now, summary=summary)

    def fail(self, now: datetime, error: TaskError) -> TaskRecord:
        """`running -> failed`."""
        return self._next(TaskState.FAILED, now, finished_at=now, error=error)

    def cancel(self, now: datetime) -> TaskRecord:
        """`pending|running -> cancelled`."""
        return self._next(TaskState.CANCELLED, now, finished_at=now)

    def interrupt(self, now: datetime, error: TaskError) -> TaskRecord:
        """`pending|running -> interrupted` after the executor was lost."""
        return self._next(TaskState.INTERRUPTED, now, finished_at=now, error=error)


__all__ = ["TaskRecord"]
