"""Runtime adapter between the task manager, scope resolver and executor."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path

from syncope.application.catalog_sync.codec import compute_plan_fingerprint
from syncope.application.catalog_sync.delete_executor import SyncDeleteExecutor
from syncope.application.catalog_sync.executor import SyncExecutor
from syncope.application.catalog_sync.planner import SyncPlanningError
from syncope.application.catalog_sync.ports import (
    CatalogPlanEvidence,
    FlatProofDeviceProtocol,
    StoredSyncPlan,
    SyncRecoveryObservation,
    SyncStepRecord,
    SyncStepState,
)
from syncope.application.catalog_sync.scope import resolve_sync_scope
from syncope.application.catalog_sync.scope_fingerprint import _config_fingerprint
from syncope.application.catalog_sync.scope_planner import ScopeSnapshotProvider, plan_scope
from syncope.application.devices.ports import (
    DeviceRegistryProtocol,
    DeviceTransportProviderProtocol,
    TransportLeaseProtocol,
)
from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.sync import SyncApplyOutcome, SyncPlanOutcome
from syncope.application.dto.tasks import SyncTaskContext, SyncTaskProgress, TaskError, TaskId
from syncope.application.errors import InvalidRequestError, SyncPlanNotFoundError
from syncope.application.evidence import SyncEvidenceError, TransportEvidenceReader
from syncope.application.tasks.ports import TaskUnitOfWorkFactory
from syncope.config.pairs import DirectoryPairsConfig
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot, is_excluded_path, path_key
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.paths.normalize import location_in_root
from syncope.domain.snapshots.models import SnapshotResult
from syncope.domain.sync.models import (
    FileStructureMode,
    FrozenSyncPlan,
    ResolvedSyncScope,
    SyncAction,
    SyncDeletePreview,
    SyncFileDelete,
    SyncTopology,
    _keys_related,
    _path_related,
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
        return await self._prepare(left, right, slot=slot, pair_id=pair_id, plan_id=plan_id, algorithm_version=2)

    async def prepare_with_deletes(
        self,
        left: DeviceEntry,
        right: DeviceEntry,
        *,
        slot: str | None,
        pair_id: str | None,
        plan_id: str,
    ) -> SyncTaskContext:
        if self._topology is SyncTopology.BIDIRECTIONAL:
            raise InvalidRequestError("DELETE sync requires a master topology")
        return await self._prepare(left, right, slot=slot, pair_id=pair_id, plan_id=plan_id, algorithm_version=3)

    async def _prepare(
        self,
        left: DeviceEntry,
        right: DeviceEntry,
        *,
        slot: str | None,
        pair_id: str | None,
        plan_id: str,
        algorithm_version: int,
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
            algorithm_version=algorithm_version,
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
        evidence = await self.plan_with_evidence(
            context,
            left,
            right,
            on_progress=on_progress,
            is_stopping=is_stopping,
        )
        return evidence.outcome

    async def plan_with_evidence(
        self,
        context: SyncTaskContext,
        left: DeviceEntry,
        right: DeviceEntry,
        *,
        on_progress: Callable[[SyncTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> CatalogPlanEvidence:
        """Build the catalog plan while exposing the exact left/right snapshots."""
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
            if context.algorithm_version == 3:
                plan = _promote_deletes(plan, left_device, right_device)
            on_progress(
                SyncTaskProgress(
                    actions_total=plan.ledger_action_count,
                    conflicts=len(plan.conflicts),
                )
            )
            return CatalogPlanEvidence(
                outcome=SyncPlanOutcome(plan=plan, apply_available=not plan.blockers),
                left_snapshot=left_result,
                right_snapshot=right_result,
            )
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
                delete_executor = SyncDeleteExecutor()
                for step in uncertain:
                    if step.action_index < len(plan.actions):
                        action = plan.actions[step.action_index]
                        observations[step.action_index] = await self._inspect_action(
                            reader,
                            action,
                            left_device,
                            left_lease.device,
                            right_device,
                            right_lease.device,
                        )
                    else:
                        delete = plan.delete_actions[step.action_index - len(plan.actions)]
                        device = (
                            left_device if delete.target.location.device_id == left_device.device_id else right_device
                        )
                        transport = left_lease.device if device is left_device else right_lease.device
                        observations[step.action_index] = await delete_executor.observe(delete, device, transport)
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


def _promote_deletes(plan: FrozenSyncPlan, left_device: Device, right_device: Device) -> FrozenSyncPlan:
    """Promote only fresh, proven previews that cannot collide with COPY."""
    candidates = plan.delete_previews if not plan.blockers else ()
    copy_physical: set[tuple[str, str]] = set()
    for action in plan.actions:
        for location in (action.source, action.target):
            if location is not None:
                kind = left_device.kind if location.device_id == left_device.device_id else right_device.kind
                copy_physical.add((location.device_id.value, path_key(kind, location.raw_path)))
    promoted: list[SyncFileDelete] = []
    seen_physical: set[tuple[str, str]] = set()
    seen_canonical: set[tuple[str, str]] = set()
    for preview in sorted(
        candidates,
        key=lambda item: (item.path.slot, str(item.path.path.value), item.target.location.device_id.value),
    ):
        canonical_key = (preview.path.slot, str(preview.path.path.value).casefold())
        if any(_path_related(conflict.path, preview.path) for conflict in plan.conflicts):
            continue
        if any(_path_related(action.path, preview.path) for action in plan.actions):
            continue
        leader = left_device if preview.leader_device_id == left_device.device_id else right_device
        target_device = left_device if preview.target.location.device_id == left_device.device_id else right_device
        if target_device.device_id == leader.device_id:
            continue
        roots = _follower_roots(plan, preview, leader)
        if not roots:
            continue
        target_key = (
            preview.target.location.device_id.value,
            path_key(target_device.kind, preview.target.location.raw_path),
        )
        if any(device_id == target_key[0] and _keys_related(key, target_key[1]) for device_id, key in copy_physical):
            continue
        if not _target_in_roots(preview, target_device, roots):
            continue
        if any(slot == canonical_key[0] and _related_text(path, canonical_key[1]) for slot, path in seen_canonical):
            continue
        if any(device_id == target_key[0] and _keys_related(key, target_key[1]) for device_id, key in seen_physical):
            continue
        seen_canonical.add(canonical_key)
        seen_physical.add(target_key)
        promoted.append(
            SyncFileDelete(
                path=preview.path,
                target=preview.target,
                leader_device_id=preview.leader_device_id,
                proof=preview.proof,
            )
        )
    promoted.sort(key=lambda item: (item.path.slot, str(item.path.path.value), item.target.location.device_id.value))
    promoted_plan = replace(
        plan,
        delete_actions=tuple(promoted),
        algorithm_version=3,
        plan_fingerprint="0" * 64,
    )
    return replace(promoted_plan, plan_fingerprint=compute_plan_fingerprint(promoted_plan))


def _follower_roots(plan: FrozenSyncPlan, preview: SyncDeletePreview, leader: Device) -> tuple[DeviceRoot, ...]:
    for slot_scope in plan.scope.slots:
        if slot_scope.slot != preview.path.slot:
            continue
        if leader.device_id == plan.left_device_id:
            return slot_scope.right_roots
        if leader.device_id == plan.right_device_id:
            return slot_scope.left_roots
    return ()


def _target_in_roots(preview: SyncDeletePreview, device: Device, roots: tuple[DeviceRoot, ...]) -> bool:
    if is_excluded_path(device, preview.target.location.raw_path):
        return False
    for root in roots:
        try:
            expected = location_in_root(preview.path, device, root)
        except Exception:
            continue
        if path_key(device.kind, expected.raw_path) == path_key(device.kind, preview.target.location.raw_path):
            return True
    return False


def _entry_device(entry: DeviceEntry) -> Device:
    if not entry.enabled or entry.device is None or entry.config_error is not None:
        raise SyncPlanningError(f"device {entry.device_id.value!r} is not runnable")
    return entry.device


__all__ = ["SyncTaskExecutor", "_entry_device"]


def _related_text(left: str, right: str) -> bool:
    return left == right or left.startswith(right.rstrip("/") + "/") or right.startswith(left.rstrip("/") + "/")
