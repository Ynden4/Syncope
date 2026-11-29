"""Runtime adapter between the task manager, scope resolver and executor."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from syncope.application.devices.ports import (
    DeviceRegistryProtocol,
    DeviceTransportProviderProtocol,
    TransportLeaseProtocol,
)
from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.sync import SyncApplyOutcome, SyncPlanOutcome
from syncope.application.dto.tasks import SyncTaskContext, SyncTaskProgress, TaskError, TaskId
from syncope.application.errors import InvalidRequestError, SyncPlanNotFoundError
from syncope.application.sync.evidence import TransportEvidenceReader
from syncope.application.sync.executor import SyncExecutor
from syncope.application.sync.planner import SyncPlanningError
from syncope.application.sync.ports import (
    FlatProofDeviceProtocol,
    StoredSyncPlan,
    SyncEvidenceError,
    SyncRecoveryObservation,
    SyncStepRecord,
    SyncStepState,
)
from syncope.application.sync.scope import resolve_sync_scope
from syncope.application.sync.scope_fingerprint import _config_fingerprint
from syncope.application.sync.scope_planner import ScopeSnapshotProvider, plan_scope
from syncope.application.tasks.ports import TaskUnitOfWorkFactory
from syncope.config.pairs import DirectoryPairsConfig
from syncope.domain.devices.models import Device, DeviceId, DeviceKind
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.snapshots.models import SnapshotResult
from syncope.domain.sync.models import (
    FileStructureMode,
    ResolvedSyncScope,
    SyncAction,
    SyncTopology,
)


class SyncTaskExecutor:
    """Runtime adapter between the task manager, scope resolver and executor.

    Planning resolves the frozen scope from the current YAML pairs, acquires two
    typed leases in a deterministic order, observes both sides, optionally
    proves the Android flat space, and builds a sealed plan with the preallocated
    plan id. Apply re-checks the current config/scope before the first mutation
    and delegates to the create-only executor.
    """

    def __init__(
        self,
        registry: DeviceRegistryProtocol,
        transports: DeviceTransportProviderProtocol,
        pairs: DirectoryPairsConfig,
        uow_factory: TaskUnitOfWorkFactory,
        *,
        topology: SyncTopology,
        structure_mode: FileStructureMode,
        leader_device_id: DeviceId | None,
        conflict_policy: str,
        audio_extensions: frozenset[str] | None,
        temp_root: Path | None = None,
        max_cache_bytes: int = 1024 * 1024 * 1024,
    ) -> None:
        self._registry = registry
        self._transports = transports
        self._pairs = pairs
        self._uow_factory = uow_factory
        self._topology = topology
        self._structure_mode = structure_mode
        self._leader_device_id = leader_device_id
        self._conflict_policy = conflict_policy
        self._audio_extensions = audio_extensions
        self._temp_root = temp_root
        self._max_cache_bytes = max_cache_bytes

    async def prepare(
        self,
        left: DeviceEntry,
        right: DeviceEntry,
        *,
        slot: str | None,
        pair_id: str | None,
        plan_id: str,
    ) -> SyncTaskContext:
        left_device = _entry_device(left)
        right_device = _entry_device(right)
        if self._topology is SyncTopology.BIDIRECTIONAL:
            if self._leader_device_id is not None:
                raise InvalidRequestError("bidirectional sync must not have a leader")
        else:
            expected_kind = DeviceKind.WINDOWS if self._topology is SyncTopology.MASTER_PC else DeviceKind.ANDROID
            if self._leader_device_id not in (left_device.device_id, right_device.device_id):
                raise InvalidRequestError("sync leader must be one of the selected devices")
            leader = left_device if self._leader_device_id == left_device.device_id else right_device
            if leader.kind is not expected_kind:
                raise InvalidRequestError("sync leader kind does not match the topology")
        if self._conflict_policy not in (
            "ask",
            "newest",
            left_device.device_id.value,
            right_device.device_id.value,
        ):
            raise InvalidRequestError("conflict policy must be ask, newest or a selected device id")
        scope = resolve_sync_scope(left_device, right_device, self._pairs, slot=slot, pair_id=pair_id)
        fingerprint = self._config_fingerprint(scope, left, right)
        return SyncTaskContext(
            left_device_id=left_device.device_id,
            right_device_id=right_device.device_id,
            topology=self._topology.value,
            structure_mode=self._structure_mode.value,
            leader_device_id=self._leader_device_id,
            pair_id=scope.pair_id,
            slot=scope.slot,
            plan_id=plan_id,
            source_fingerprint=None,
            target_fingerprint=None,
            config_fingerprint=fingerprint,
            algorithm_version=2,
        )

    async def plan(
        self,
        context: SyncTaskContext,
        left: DeviceEntry,
        right: DeviceEntry,
        *,
        on_progress: Callable[[SyncTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> SyncPlanOutcome:
        left_device = _entry_device(left)
        right_device = _entry_device(right)
        scope = resolve_sync_scope(
            left_device,
            right_device,
            self._pairs,
            slot=context.slot,
            pair_id=context.pair_id,
        )
        if self._config_fingerprint(scope, left, right) != context.config_fingerprint:
            raise SyncPlanningError("sync configuration changed while the task was queued")
        if is_stopping():
            raise asyncio.CancelledError
        leases: list[TransportLeaseProtocol] = []
        try:
            left_lease = await self._transports.acquire(left)
            leases.append(left_lease)
            right_lease = await self._transports.acquire(right)
            leases.append(right_lease)
            provider = ScopeSnapshotProvider()
            left_result = await provider.snapshot(left_lease.device, left_device, scope)
            right_result = await provider.snapshot(right_lease.device, right_device, scope)
            if is_stopping():
                raise asyncio.CancelledError
            proofs: dict[DeviceId, SnapshotResult] = {}
            if self._structure_mode is FileStructureMode.FLAT:
                for device, transport, left_side in (
                    (left_device, left_lease.device, True),
                    (right_device, right_lease.device, False),
                ):
                    if not isinstance(transport, FlatProofDeviceProtocol):
                        continue
                    roots = tuple(
                        root
                        for slot_scope in scope.slots
                        for root in (slot_scope.left_roots if left_side else slot_scope.right_roots)
                    )
                    if roots:
                        proofs[device.device_id] = await transport.take_flat_proof(roots)
            plan = await plan_scope(
                left_result,
                right_result,
                left_device,
                right_device,
                scope,
                topology=self._topology,
                structure_mode=self._structure_mode,
                leader_device_id=self._leader_device_id,
                conflict_policy=self._conflict_policy,
                audio_extensions=self._audio_extensions,
                transports={left_device.device_id: left_lease.device, right_device.device_id: right_lease.device},
                flat_proofs=proofs,
                config_context=self._entry_context(left, right),
                id_factory=lambda: context.plan_id,
            )
            on_progress(
                SyncTaskProgress(
                    actions_total=len(plan.actions),
                    conflicts=len(plan.conflicts),
                )
            )
            return SyncPlanOutcome(plan=plan, apply_available=not plan.blockers)
        finally:
            for lease in reversed(leases):
                with contextlib.suppress(BaseException):
                    await lease.aclose()

    async def apply(
        self,
        stored: StoredSyncPlan,
        *,
        task_id: TaskId,
        on_progress: Callable[[SyncTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> SyncApplyOutcome:
        plan = stored.plan
        left_entry = self._registry.get(plan.left_device_id)
        right_entry = self._registry.get(plan.right_device_id)
        left_device = _entry_device(left_entry)
        right_device = _entry_device(right_entry)
        try:
            scope = resolve_sync_scope(
                left_device,
                right_device,
                self._pairs,
                slot=plan.scope.slot,
                pair_id=plan.scope.pair_id,
            )
        except Exception as exc:
            return SyncApplyOutcome(
                delete_previews=tuple(
                    f"{preview.path.slot}/{preview.path.path.value}" for preview in plan.delete_previews
                ),
                requires_new_plan=True,
                error=TaskError("sync_stale_plan", f"sync scope is no longer valid: {type(exc).__name__}"),
            )
        if self._config_fingerprint(scope, left_entry, right_entry) != plan.config_fingerprint:
            return SyncApplyOutcome(
                delete_previews=tuple(
                    f"{preview.path.slot}/{preview.path.path.value}" for preview in plan.delete_previews
                ),
                requires_new_plan=True,
                error=TaskError("sync_stale_plan", "sync configuration changed since the plan was created"),
            )
        # Partial revalidation: the sealed artifact, claim ownership, scope and
        # config fingerprint were checked above. Per-action source/target
        # observations happen inside SyncExecutor before the first mutation and
        # again immediately before each dispatch, so a full dry-plan replay is
        # unnecessary and would double the scan cost.
        executor = SyncExecutor(
            self._registry,
            self._transports,
            self._uow_factory,
            temp_root=self._temp_root,
            max_cache_bytes=self._max_cache_bytes,
        )
        return await executor.apply(
            stored,
            task_id=task_id,
            on_progress=on_progress,
            is_stopping=is_stopping,
        )

    async def inspect(self, plan_id: str) -> tuple[StoredSyncPlan, tuple[SyncStepRecord, ...]]:
        """Read-only targeted observation of uncertain steps; never replays."""
        async with self._uow_factory() as uow:
            stored = await uow.sync.get(plan_id)
            steps = await uow.sync.list_steps(plan_id)
        if stored is None:
            raise SyncPlanNotFoundError(f"unknown or unusable sync plan: {plan_id}")
        uncertain = [step for step in steps if step.state is SyncStepState.UNCERTAIN]
        if not uncertain or stored.apply_task_id is None:
            return stored, steps
        plan = stored.plan
        observations: dict[int, SyncRecoveryObservation] = {}
        leases: list[TransportLeaseProtocol] = []
        try:
            left_entry = self._registry.get(plan.left_device_id)
            right_entry = self._registry.get(plan.right_device_id)
            left_device = _entry_device(left_entry)
            right_device = _entry_device(right_entry)
            scope = resolve_sync_scope(
                left_device,
                right_device,
                self._pairs,
                slot=plan.scope.slot,
                pair_id=plan.scope.pair_id,
            )
            if self._config_fingerprint(scope, left_entry, right_entry) != plan.config_fingerprint:
                observations = {step.action_index: SyncRecoveryObservation.UNKNOWN for step in uncertain}
            else:
                left_lease = await self._transports.acquire(left_entry)
                leases.append(left_lease)
                right_lease = await self._transports.acquire(right_entry)
                leases.append(right_lease)
                reader = TransportEvidenceReader()
                for step in uncertain:
                    action = plan.actions[step.action_index]
                    observations[step.action_index] = await self._inspect_action(
                        reader,
                        action,
                        left_device,
                        left_lease.device,
                        right_device,
                        right_lease.device,
                    )
        except Exception:
            observations = {step.action_index: SyncRecoveryObservation.UNKNOWN for step in uncertain}
        finally:
            for lease in reversed(leases):
                with contextlib.suppress(BaseException):
                    await lease.aclose()
        async with self._uow_factory() as uow:
            for index, observation in observations.items():
                await uow.sync.record_observation(plan.plan_id, index, observation)
            await uow.commit()
            stored = await uow.sync.get(plan_id)
            steps = await uow.sync.list_steps(plan_id)
        if stored is None:
            raise SyncPlanNotFoundError(f"unknown or unusable sync plan: {plan_id}")
        return stored, steps

    async def _inspect_action(
        self,
        reader: TransportEvidenceReader,
        action: SyncAction,
        left_device: Device,
        left_transport: BaseDevice,
        right_device: Device,
        right_transport: BaseDevice,
    ) -> SyncRecoveryObservation:
        source = action.source
        assert source is not None
        if source.device_id == left_device.device_id:
            source_device, source_transport = left_device, left_transport
        else:
            source_device, source_transport = right_device, right_transport
        if action.target.device_id == left_device.device_id:
            target_device, target_transport = left_device, left_transport
        else:
            target_device, target_transport = right_device, right_transport
        try:
            source_observed = await reader.observe(source_transport, source_device, (source,))
            target_observed = await reader.observe(target_transport, target_device, (action.target,))
        except SyncEvidenceError:
            return SyncRecoveryObservation.UNKNOWN
        target = target_observed[0]
        if target is not None:
            expected_modified = action.expected_modified_at
            assert expected_modified is not None
            if target.size == action.expected_size and int(target.modified_at.timestamp()) == int(
                expected_modified.timestamp()
            ):
                return SyncRecoveryObservation.MATCHES_EXPECTED
            return SyncRecoveryObservation.DIVERGENT
        if source_observed[0] is None:
            return SyncRecoveryObservation.UNKNOWN
        return SyncRecoveryObservation.ABSENT_NOW

    def _entry_context(self, left: DeviceEntry, right: DeviceEntry) -> dict[str, object]:
        return {
            "left_fingerprint": left.fingerprint,
            "right_fingerprint": right.fingerprint,
            "left_serial": left.serial,
            "right_serial": right.serial,
            "left_options": asdict(left.options),
            "right_options": asdict(right.options),
        }

    def _config_fingerprint(
        self,
        scope: ResolvedSyncScope,
        left: DeviceEntry,
        right: DeviceEntry,
    ) -> str:
        return _config_fingerprint(
            scope,
            _entry_device(left),
            _entry_device(right),
            self._topology,
            self._structure_mode,
            self._leader_device_id,
            self._conflict_policy,
            self._audio_extensions,
            self._entry_context(left, right),
        )


def _entry_device(entry: DeviceEntry) -> Device:
    if not entry.enabled or entry.device is None or entry.config_error is not None:
        raise SyncPlanningError(f"device {entry.device_id.value!r} is not runnable")
    return entry.device


__all__ = ["SyncTaskExecutor", "_entry_device"]
