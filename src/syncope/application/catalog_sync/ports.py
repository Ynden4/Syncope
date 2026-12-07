"""Application contracts consumed by synchronization (ADR-0030)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable

from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.sync import SyncApplyOutcome, SyncPlanOutcome
from syncope.application.dto.tasks import SyncTaskContext, SyncTaskProgress, TaskId
from syncope.domain.devices.models import Device, DeviceId, DeviceRoot
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.snapshots.models import DeviceSnapshot, SnapshotResult
from syncope.domain.sync.models import FileEvidence, FrozenSyncPlan, ResolvedSyncScope, SyncPlan


@dataclass(frozen=True, slots=True)
class CatalogPlanEvidence:
    """A sealed catalog plan together with the exact snapshots it was built from.

    Full sync reuses these snapshots for deletion decisions instead of scanning
    the same scope a second time.
    """

    outcome: SyncPlanOutcome
    left_snapshot: SnapshotResult
    right_snapshot: SnapshotResult


class SyncSnapshotProviderProtocol(Protocol):
    """Scope-aware read-only snapshot source for one configured device."""

    async def snapshot(
        self,
        transport: BaseDevice,
        device: Device,
        scope: ResolvedSyncScope,
    ) -> SnapshotResult:
        """Observe exactly the frozen scope; completeness stays explicit."""
        ...


class LegacySyncSnapshotProviderProtocol(Protocol):
    """Legacy provider used by the mutable planner until the scope-aware path lands."""

    async def snapshot(self, device_id: DeviceId) -> tuple[Device, DeviceSnapshot]: ...


class SyncPlannerProtocol(Protocol):
    """Pure planner contract for the legacy mutable plan."""

    def plan(
        self,
        left: DeviceSnapshot,
        right: DeviceSnapshot,
        left_device: Device,
        right_device: Device,
        *,
        scope_slot: str | None = None,
    ) -> SyncPlan: ...


class SyncEvidenceReader(Protocol):
    """Targeted, all-or-nothing observation of exact file locations."""

    async def observe(
        self,
        transport: BaseDevice,
        expected: Device,
        locations: tuple[DeviceLocation, ...],
    ) -> tuple[FileEvidence | None, ...]:
        """Return evidence per location; `None` only for a proven absence."""
        ...


@runtime_checkable
class FlatProofDeviceProtocol(Protocol):
    """Optional structural capability of devices that can prove a flat walk."""

    async def take_flat_proof(self, roots: tuple[DeviceRoot, ...]) -> SnapshotResult:
        """Walk every selected root and report explicit coverage issues."""
        ...


class SyncStepState(StrEnum):
    """Durable state of one plan action."""

    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


class SyncRecoveryObservation(StrEnum):
    """Most recent read-only inspection result of one uncertain step."""

    ABSENT_NOW = "absent_now"
    MATCHES_EXPECTED = "matches_expected"
    DIVERGENT = "divergent"
    UNKNOWN = "unknown"


SyncRecoveryObservationAlias = SyncRecoveryObservation
SyncRecoveryObservation = SyncRecoveryObservation


@dataclass(frozen=True, slots=True)
class SyncStepRecord:
    """Persisted state and latest observation of one action."""

    action_index: int
    state: SyncStepState
    code: str | None = None
    observation: SyncRecoveryObservation | None = None


@dataclass(frozen=True, slots=True)
class StoredSyncPlan:
    """A decoded plan and the tasks that produced and claimed it."""

    plan_task_id: TaskId
    apply_task_id: TaskId | None
    plan: FrozenSyncPlan

    @property
    def ledger_action_count(self) -> int:
        return self.plan.ledger_action_count


StoredSyncPlanAlias = StoredSyncPlan
StoredSyncPlan = StoredSyncPlan


class SyncPlanRepositoryProtocol(Protocol):
    """Strict persistence boundary for sealed plans and their step ledger."""

    async def save(self, plan_task_id: TaskId, plan: FrozenSyncPlan) -> None: ...

    async def get(self, plan_id: str) -> StoredSyncPlan | None: ...

    async def get_for_apply(self, plan_id: str) -> StoredSyncPlan | None: ...

    async def claim(self, plan_id: str, apply_task_id: TaskId, action_count: int) -> bool: ...

    async def claim_for_full_sync(
        self,
        plan_id: str,
        apply_task_id: TaskId,
        action_count: int,
    ) -> bool: ...

    async def transition_step(
        self,
        plan_id: str,
        index: int,
        expected: SyncStepState,
        updated: SyncStepState,
        code: str | None = None,
    ) -> None: ...

    async def list_steps(self, plan_id: str) -> tuple[SyncStepRecord, ...]: ...

    async def record_observation(
        self,
        plan_id: str,
        index: int,
        observation: SyncRecoveryObservation,
    ) -> None: ...

    async def recover_apply(self, apply_task_id: TaskId, code: str) -> None:
        """Mark running steps of a lost apply task uncertain in the caller UoW."""
        ...


class SyncWorkspaceProtocol(Protocol):
    """Staging workspace lifecycle and quota owned outside application code."""

    @property
    def max_cache_bytes(self) -> int: ...

    async def start(self) -> None: ...

    def new_staging_path(self, raw_path: str) -> Path: ...

    async def reserve(self, size: int) -> None: ...

    async def release(self, size: int) -> None: ...

    def discard(self, path: Path) -> None: ...

    async def close(self) -> None: ...

    async def cleanup_orphan_runs(self) -> int: ...

    def ensure_outside_roots(self, managed_roots: tuple[Path, ...]) -> None: ...


type SyncWorkspaceFactory = Callable[[], SyncWorkspaceProtocol]


class SyncTaskExecutorProtocol(Protocol):
    """Typed boundary between the task manager and the sync executor.

    The executor owns transport acquisition, the read-only dry plan, plan
    persistence decisions and the create-only apply. It must not be called
    inside a database transaction; the manager only journals outcomes.
    """

    async def prepare(
        self,
        left: DeviceEntry,
        right: DeviceEntry,
        *,
        slot: str | None,
        pair_id: str | None,
        plan_id: str,
    ) -> SyncTaskContext: ...

    async def plan(
        self,
        context: SyncTaskContext,
        left: DeviceEntry,
        right: DeviceEntry,
        *,
        on_progress: Callable[[SyncTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> SyncPlanOutcome: ...

    async def apply(
        self,
        stored: StoredSyncPlan,
        *,
        task_id: TaskId,
        on_progress: Callable[[SyncTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> SyncApplyOutcome: ...


@runtime_checkable
class SyncDeletePreparationProtocol(Protocol):
    """Optional capability for opt-in schema-v2 DELETE planning."""

    async def prepare_with_deletes(
        self,
        left: DeviceEntry,
        right: DeviceEntry,
        *,
        slot: str | None,
        pair_id: str | None,
        plan_id: str,
    ) -> SyncTaskContext: ...


__all__ = [
    "CatalogPlanEvidence",
    "FlatProofDeviceProtocol",
    "LegacySyncSnapshotProviderProtocol",
    "SyncDeletePreparationProtocol",
    "SyncEvidenceReader",
    "SyncPlanRepositoryProtocol",
    "SyncPlannerProtocol",
    "SyncSnapshotProviderProtocol",
    "SyncWorkspaceFactory",
    "SyncWorkspaceProtocol",
]
