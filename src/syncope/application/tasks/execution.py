"""Shared runtime state of a submitted task."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from syncope.application.catalog_sync.ports import StoredSyncPlan
from syncope.application.dto.catalog import CatalogScanOutcome
from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.full_sync import FullSyncRunOutcome
from syncope.application.dto.playlists import PlaylistScanOutcome
from syncope.application.dto.sync import SyncApplyOutcome, SyncPlanOutcome
from syncope.application.dto.tasks import (
    CatalogTaskProgress,
    FullSyncTaskProgress,
    MatchingTaskProgress,
    PlaylistSyncTaskProgress,
    PlaylistTaskProgress,
    SyncTaskProgress,
    TaskProgress,
    TaskRecord,
)
from syncope.application.errors import TaskJournalError
from syncope.application.matching.ports import MatchingOutcome, MatchingPreparation
from syncope.application.playlists.sync.models import FrozenPlaylistPlan
from syncope.application.playlists.sync.planner import PlaylistSyncPreparation
from syncope.application.playlists.sync.ports import (
    PlaylistDiscoveryOutcome,
    PlaylistSyncApplyOutcome,
    PlaylistSyncInspectOutcome,
    PlaylistSyncPlanOutcome,
)
from syncope.domain.devices.scan import ScanResult

type ProgressPresenter = Callable[
    [TaskProgress | CatalogTaskProgress | PlaylistTaskProgress | MatchingTaskProgress],
    Awaitable[None],
]
type PlaylistSyncPresenter = Callable[[PlaylistSyncTaskProgress], Awaitable[None]]
type TaskResult = (
    ScanResult
    | CatalogScanOutcome
    | PlaylistScanOutcome
    | MatchingOutcome
    | SyncPlanOutcome
    | SyncApplyOutcome
    | PlaylistSyncPlanOutcome
    | PlaylistDiscoveryOutcome
    | PlaylistSyncApplyOutcome
    | PlaylistSyncInspectOutcome
    | FullSyncRunOutcome
    | None
)
type TaskLatestProgress = (
    TaskProgress
    | CatalogTaskProgress
    | PlaylistTaskProgress
    | MatchingTaskProgress
    | SyncTaskProgress
    | PlaylistSyncTaskProgress
    | FullSyncTaskProgress
)


class TransportAcquisitionError(Exception):
    """Internal marker separating connection failures from scan failures."""

    def __init__(self, original: Exception) -> None:
        super().__init__(str(original))
        self.original = original


@dataclass(frozen=True, slots=True)
class TaskOutcome:
    """Result of one task.

    `result` carries the full entry list and is available only to the caller
    that awaited the execution in this process; it is never journaled.
    """

    record: TaskRecord
    result: TaskResult = None


@dataclass(slots=True)
class TaskExecution:
    """Runtime state of one submitted task."""

    record: TaskRecord
    done: asyncio.Future[TaskOutcome]
    entry: DeviceEntry | None = None
    matching: MatchingPreparation | None = None
    sync: StoredSyncPlan | None = None
    sync_entries: tuple[DeviceEntry, DeviceEntry] | None = None
    plan_id: str | None = None
    playlist_sync_entries: tuple[DeviceEntry, DeviceEntry] | None = None
    playlist_preparation: PlaylistSyncPreparation | None = None
    playlist_plan_id: str | None = None
    playlist_plan: FrozenPlaylistPlan | None = None
    playlist_save: bool = False
    playlist_accept_unverified: bool = False
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    journal_wakeup: asyncio.Event = field(default_factory=asyncio.Event)
    presenter_wakeup: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    latest: TaskLatestProgress = field(default_factory=TaskProgress)
    presenter: ProgressPresenter | PlaylistSyncPresenter | None = None
    cancel_requested: bool = False
    finalizing: bool = False
    journal_failure: TaskJournalError | None = None

    def stopping(self) -> bool:
        """Read the stop flag again after an asynchronous write or wait."""
        return self.finalizing


__all__ = [
    "PlaylistSyncPresenter",
    "ProgressPresenter",
    "TaskExecution",
    "TaskLatestProgress",
    "TaskOutcome",
    "TaskResult",
    "TransportAcquisitionError",
]
