"""Narrow ports used by full-sync planning and execution (ADR-0033)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.full_sync import FullSyncRunOutcome
from syncope.application.dto.tasks import (
    FullSyncTaskContext,
    FullSyncTaskProgress,
    SyncTaskContext,
    SyncTaskProgress,
    TaskId,
)
from syncope.application.full_sync.models import (
    FullSyncActionKind,
    FullSyncActionState,
    FullSyncPhase,
    FullSyncPlan,
)
from syncope.application.playlists.sync.missing import MissingScopeSpec
from syncope.application.playlists.sync.models import (
    CopyProjection,
    FrozenPlaylistPlan,
)
from syncope.application.settings.enums import MissingEntriesMode
from syncope.domain.devices.models import DeviceId
from syncope.domain.tracks.models import Track, TrackId

if TYPE_CHECKING:
    from syncope.application.catalog_sync.ports import CatalogPlanEvidence
    from syncope.application.playlists.sync.planner import PlaylistSyncPreparation


class CatalogLookupRepositoryProtocol(Protocol):
    """Read-only catalog ownership lookup used by deletion planning."""

    async def lookup_locations(
        self,
        keys: Sequence[tuple[DeviceId, str]],
    ) -> Mapping[tuple[str, str], Track]: ...


class PlaylistReferenceRepositoryProtocol(Protocol):
    """Read-only database view of track references in managed playlists."""

    async def track_ids_referenced_outside(
        self,
        track_ids: Sequence[object],
        *,
        excluded_locations: Sequence[tuple[str, str]] = (),
    ) -> frozenset[str]: ...

    async def track_ids_referenced_in(
        self,
        track_ids: Sequence[object],
        *,
        locations: Sequence[tuple[str, str]],
    ) -> frozenset[str]: ...


class FullSyncUoWProtocol(Protocol):
    """The read-only unit-of-work surface needed before execution."""

    catalog: CatalogLookupRepositoryProtocol
    playlists: PlaylistReferenceRepositoryProtocol

    async def __aenter__(self) -> FullSyncUoWProtocol: ...

    async def __aexit__(self, *args: object) -> None: ...


FullSyncUoWFactoryProtocol = Callable[[], AbstractAsyncContextManager[FullSyncUoWProtocol]]


@dataclass(frozen=True, slots=True)
class PlannedFullSyncAction:
    """One row the durable ledger must contain for a sealed plan."""

    index: int
    phase: FullSyncPhase
    kind: FullSyncActionKind
    subplan_index: int
    device_id: str | None
    path: str | None
    track_id: TrackId | None = None


@dataclass(frozen=True, slots=True)
class FullSyncActionRecord:
    """Durable state of one ledger row."""

    index: int
    phase: FullSyncPhase
    kind: FullSyncActionKind
    subplan_index: int
    state: FullSyncActionState
    code: str | None = None
    observation: str | None = None
    device_id: str | None = None
    path: str | None = None
    track_id: TrackId | None = None


@dataclass(frozen=True, slots=True)
class StoredFullSyncRun:
    """A decoded run artifact with its ledger state."""

    task_id: TaskId
    plan: FullSyncPlan
    state: str
    current_phase: FullSyncPhase
    actions: tuple[FullSyncActionRecord, ...]
    error_code: str | None = None
    artifact_sha256: str = ""


class FullSyncTaskExecutorProtocol(Protocol):
    """Task-runner surface of one durable full-sync execution."""

    async def execute(
        self,
        task_id: TaskId,
        context: FullSyncTaskContext,
        *,
        on_progress: Callable[[FullSyncTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> FullSyncRunOutcome: ...


class FullSyncRepositoryProtocol(Protocol):
    """Durable run ledger used by submission, runner and recovery."""

    async def create(self, task_id: TaskId, plan: FullSyncPlan) -> None: ...

    async def get(self, task_id: TaskId) -> StoredFullSyncRun | None: ...

    async def get_by_plan(self, plan_id: str) -> StoredFullSyncRun | None: ...

    async def set_phase(self, task_id: TaskId, phase: FullSyncPhase) -> None: ...

    async def set_run_state(self, task_id: TaskId, state: str, error_code: str | None = None) -> None: ...

    async def finish(
        self,
        task_id: TaskId,
        *,
        complete: bool,
        requires_new_plan: bool,
        warnings: tuple[str, ...],
        error_code: str | None = None,
    ) -> None: ...

    async def mark_action(
        self,
        task_id: TaskId,
        index: int,
        state: FullSyncActionState,
        *,
        code: str | None = None,
        observation: str | None = None,
    ) -> None: ...

    async def recover(self, task_id: TaskId, code: str) -> None: ...


class CatalogPlanningPort(Protocol):
    """Catalog planner surface used by the two-stage full-sync planner."""

    async def prepare(
        self,
        left: DeviceEntry,
        right: DeviceEntry,
        *,
        slot: str | None,
        pair_id: str | None,
        plan_id: str,
    ) -> SyncTaskContext: ...

    async def plan_with_evidence(
        self,
        context: SyncTaskContext,
        left: DeviceEntry,
        right: DeviceEntry,
        *,
        on_progress: Callable[[SyncTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> CatalogPlanEvidence: ...


class PlaylistPlanningPort(Protocol):
    """Playlist planner surface used by the two-stage full-sync planner."""

    async def prepare(
        self,
        left_device_id: DeviceId,
        right_device_id: DeviceId,
        pair_id: str | None,
        *,
        pair_ids: Sequence[str] | None = None,
        missing_entries_mode: MissingEntriesMode | None = None,
    ) -> PlaylistSyncPreparation: ...

    async def plan(
        self,
        preparation: PlaylistSyncPreparation,
        *,
        projection: CopyProjection | None = None,
        suppressed_path_keys: frozenset[tuple[str, str]] = frozenset(),
        schema_version: int = 2,
        missing_scope: Sequence[MissingScopeSpec] | None = None,
        allow_missing_playlists: bool = False,
    ) -> FrozenPlaylistPlan: ...


__all__ = [
    "CatalogLookupRepositoryProtocol",
    "CatalogPlanningPort",
    "FullSyncActionRecord",
    "FullSyncRepositoryProtocol",
    "FullSyncTaskExecutorProtocol",
    "FullSyncUoWFactoryProtocol",
    "FullSyncUoWProtocol",
    "PlannedFullSyncAction",
    "PlaylistPlanningPort",
    "PlaylistReferenceRepositoryProtocol",
    "StoredFullSyncRun",
]
