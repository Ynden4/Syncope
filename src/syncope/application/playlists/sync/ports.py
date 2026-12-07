"""Application contracts for playlist discovery and sync tasks."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from syncope.application.dto.tasks import PlaylistSyncTaskProgress, TaskId

if TYPE_CHECKING:
    from syncope.application.dto.devices import DeviceEntry
    from syncope.application.playlists.sync.discovery import DiscoveryReport
    from syncope.application.playlists.sync.executor import ApplyReport, InspectReport
    from syncope.application.playlists.sync.models import FrozenPlaylistPlan
    from syncope.application.playlists.sync.planner import PlaylistSyncPreparation


@dataclass(frozen=True, slots=True)
class PlaylistSyncPlanOutcome:
    """One sealed playlist plan plus whether apply is immediately available."""

    plan: FrozenPlaylistPlan
    apply_available: bool = True


@dataclass(frozen=True, slots=True)
class PlaylistDiscoveryOutcome:
    """One automatic discovery result."""

    report: DiscoveryReport


@dataclass(frozen=True, slots=True)
class PlaylistSyncApplyOutcome:
    """One apply result."""

    report: ApplyReport


@dataclass(frozen=True, slots=True)
class PlaylistSyncInspectOutcome:
    """One read-only inspection result."""

    report: InspectReport


type PlaylistSyncProgressCallback = Callable[[PlaylistSyncTaskProgress], None]
type StopCheck = Callable[[], bool]


class PlaylistBackupExportProtocol(Protocol):
    """Validation and exclusive export of stored playlist backups."""

    def validate(self, backup_dir: Path, managed_roots: tuple[Path, ...]) -> None: ...

    def export(
        self,
        backup_dir: Path,
        managed_roots: tuple[Path, ...],
        plan_id: str,
        index: int,
        payload: bytes,
    ) -> str: ...


class PlaylistDiscoveryRepositoryProtocol(Protocol):
    """Persistence of automatic discovery reports, separate from the plan ledger."""

    async def save_discovery_report(self, task_id: TaskId, report: DiscoveryReport) -> None: ...

    async def get_discovery_report(self, task_id: TaskId) -> DiscoveryReport | None: ...


class PlaylistSyncTaskExecutorProtocol(Protocol):
    """Durable playlist discovery/plan/apply boundary used by TaskManager."""

    async def discover(
        self,
        left: DeviceEntry,
        right: DeviceEntry,
        *,
        save: bool,
        accept_unverified: bool = False,
        on_progress: PlaylistSyncProgressCallback | None = None,
        is_stopping: StopCheck = lambda: False,
    ) -> PlaylistDiscoveryOutcome: ...

    async def prepare(
        self,
        left: DeviceEntry,
        right: DeviceEntry,
        pair_id: str | None,
    ) -> PlaylistSyncPreparation: ...

    async def validate_apply(self, plan: FrozenPlaylistPlan) -> None: ...

    async def plan(
        self,
        preparation: PlaylistSyncPreparation,
        *,
        on_progress: PlaylistSyncProgressCallback | None = None,
        is_stopping: StopCheck = lambda: False,
    ) -> PlaylistSyncPlanOutcome: ...

    async def apply(
        self,
        plan_id: str,
        task_id: TaskId,
        left: DeviceEntry,
        right: DeviceEntry,
        *,
        on_progress: PlaylistSyncProgressCallback | None = None,
        is_stopping: StopCheck = lambda: False,
    ) -> PlaylistSyncApplyOutcome: ...

    async def inspect(
        self,
        plan_id: str,
        left: DeviceEntry,
        right: DeviceEntry,
        *,
        backup_dir: Path | None = None,
    ) -> PlaylistSyncInspectOutcome: ...


__all__ = [
    "PlaylistBackupExportProtocol",
    "PlaylistDiscoveryOutcome",
    "PlaylistDiscoveryRepositoryProtocol",
    "PlaylistSyncApplyOutcome",
    "PlaylistSyncInspectOutcome",
    "PlaylistSyncPlanOutcome",
    "PlaylistSyncProgressCallback",
    "PlaylistSyncTaskExecutorProtocol",
    "StopCheck",
]
