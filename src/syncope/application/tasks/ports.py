"""Journal ports consumed by the task manager (ADR-0026).

The SQL implementation lives in `syncope.db` and depends on these contracts,
not the other way round. No ORM or application types are added to the domain
for the sake of the pre-existing track/playlist unit of work.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Protocol, Self

from syncope.application.catalog_sync.ports import SyncPlanRepositoryProtocol
from syncope.application.dto.tasks import (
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
)
from syncope.application.full_sync.ports import FullSyncRepositoryProtocol
from syncope.application.playlists.sync.models import PlaylistSyncRepositoryProtocol
from syncope.application.playlists.sync.ports import PlaylistDiscoveryRepositoryProtocol
from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.tracks.models import Track, TrackId, TrackLocationObservation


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
            | FullSyncTaskProgress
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


class FullSyncCatalogCleanupProtocol(Protocol):
    """Catalog reads and writes needed by the final full-sync transaction."""

    async def lookup_locations(
        self,
        keys: list[tuple[DeviceId, str]],
    ) -> Mapping[tuple[str, str], Track]: ...

    async def ingest_locations(
        self,
        track_id: TrackId,
        observations: tuple[TrackLocationObservation, ...],
    ) -> int: ...


class FullSyncDeletionCleanupProtocol(Protocol):
    """Track deletion needed by the final full-sync transaction."""

    async def hard_delete_tracks(self, track_ids: tuple[TrackId, ...]) -> int: ...


class FullSyncPlaylistCleanupProtocol(Protocol):
    """Playlist reference recheck needed before the final commit."""

    async def remove_playlist_locations(self, locations: tuple[DeviceLocation, ...]) -> int: ...

    async def track_ids_referenced_outside(
        self,
        track_ids: tuple[TrackId, ...],
        *,
        excluded_locations: tuple[tuple[str, str], ...] = (),
    ) -> frozenset[str]: ...

    async def reassign_track_references(
        self,
        source_track_id: TrackId,
        target_track_id: TrackId,
    ) -> int: ...


class TaskUnitOfWorkProtocol(Protocol):
    """One short transaction; external I/O never happens inside it."""

    tasks: TaskJournalProtocol
    sync: SyncPlanRepositoryProtocol
    playlist_sync: PlaylistSyncRepositoryProtocol
    playlist_discovery: PlaylistDiscoveryRepositoryProtocol
    full_sync: FullSyncRepositoryProtocol
    catalog: FullSyncCatalogCleanupProtocol
    deletion: FullSyncDeletionCleanupProtocol
    playlists: FullSyncPlaylistCleanupProtocol

    async def __aenter__(self) -> Self: ...

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


type TaskUnitOfWorkFactory = Callable[[], TaskUnitOfWorkProtocol]
type Clock = Callable[[], datetime]
type TaskIdFactory = Callable[[], TaskId]
