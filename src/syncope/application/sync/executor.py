"""Fail-stop create-only execution of a sealed synchronization plan (ADR-0030).

The executor performs one full read-only precheck before the first mutation.
Every action then moves through the durable CAS ledger `pending -> running ->
done|failed|uncertain`; there is no retry and no delete. A failure leaves the
remaining steps pending and requires a new plan.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from syncope.application.devices.ports import (
    DeviceRegistryProtocol,
    DeviceTransportProviderProtocol,
    TransportLeaseProtocol,
)
from syncope.application.dto.sync import SyncApplyOutcome
from syncope.application.dto.tasks import SyncTaskProgress, TaskError, TaskId
from syncope.application.errors import CatalogConfigurationError, DeviceNotRunnableError
from syncope.application.sync.ports import StoredSyncPlan, SyncStepRecord, SyncStepState
from syncope.application.tasks.ports import TaskUnitOfWorkFactory
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, device_path, path_key
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.snapshots.models import SnapshotScopeKind, TrackSnapshot
from syncope.domain.sync.models import FrozenSyncPlan, SyncAction, SyncActionKind
from syncope.infra.cache.workspace import CatalogWorkspace, cleanup_orphan_runs, ensure_outside_roots

_HASH_CHUNK = 1024 * 1024


class _PublishState:
    """Tracks whether the target publication request was dispatched."""

    published: bool = False

    def mark(self) -> None:
        self.published = True


class SyncExecutionError(RuntimeError):
    """A physical action could not be completed safely."""


@dataclass(slots=True)
class SyncStep:
    """Runtime state of one planned action."""

    action: SyncAction
    state: SyncStepState = SyncStepState.PENDING
    code: str | None = None


@dataclass(frozen=True, slots=True)
class SyncExecutionResult:
    """Final counts of one apply; steps after the first failure stay pending."""

    plan_id: str
    steps: tuple[SyncStep, ...]
    completed: int = 0
    failed: int = 0
    uncertain: int = 0
    pending: int = 0
    requires_new_plan: bool = False
    blocked: bool = False
    delete_previews: tuple[str, ...] = ()
    error: TaskError | None = None
    diagnostics: tuple[str, ...] = field(default_factory=tuple)

    @property
    def complete(self) -> bool:
        return (
            self.error is None and self.failed == 0 and self.uncertain == 0 and self.pending == 0 and not self.blocked
        )


class SyncExecutor:
    """Create-only executor over the existing device ports and step ledger."""

    def __init__(
        self,
        registry: DeviceRegistryProtocol,
        transports: DeviceTransportProviderProtocol,
        uow_factory: TaskUnitOfWorkFactory,
        *,
        temp_root: Path | None = None,
        max_cache_bytes: int = 1024 * 1024 * 1024,
    ) -> None:
        self._registry = registry
        self._transports = transports
        self._uow_factory = uow_factory
        self._temp_root = temp_root
        self._max_cache_bytes = max_cache_bytes

    async def apply(
        self,
        stored: StoredSyncPlan,
        *,
        task_id: TaskId,
        on_progress: Callable[[SyncTaskProgress], None] | None = None,
        is_stopping: Callable[[], bool] = lambda: False,
    ) -> SyncApplyOutcome:
        """Manager-facing apply; never raises for a normal failed/uncertain step."""
        result = await self.execute(
            stored.plan,
            task_id=task_id,
            on_progress=on_progress,
            is_stopping=is_stopping,
        )
        return SyncApplyOutcome(
            completed=result.completed,
            failed=result.failed,
            uncertain=result.uncertain,
            delete_previews=result.delete_previews,
            blocked=result.blocked,
            requires_new_plan=result.requires_new_plan,
            error=result.error,
        )

    async def execute(
        self,
        plan: FrozenSyncPlan,
        *,
        task_id: TaskId,
        on_progress: Callable[[SyncTaskProgress], None] | None = None,
        is_stopping: Callable[[], bool] = lambda: False,
    ) -> SyncExecutionResult:
        """Precheck every action, then execute COPY actions without retry."""
        del task_id  # the ledger is addressed by the plan id; kept for audit symmetry
        if plan.blockers:
            return self._precheck_result(plan, "sync_plan_blocked", "plan has global blockers")
        steps = [SyncStep(action) for action in plan.actions]
        previews = tuple(f"{preview.path.slot}/{preview.path.path.value}" for preview in plan.delete_previews)
        if not plan.actions:
            self._report(plan, steps, on_progress)
            return SyncExecutionResult(
                plan_id=plan.plan_id,
                steps=tuple(steps),
                blocked=bool(plan.blockers),
                delete_previews=previews,
            )

        try:
            devices, leases = await self._acquire_all(plan)
        except Exception as exc:
            return self._precheck_result(
                plan,
                "sync_transport_failed",
                f"cannot acquire sync transports: {type(exc).__name__}: {exc}",
                previews=previews,
            )
        workspace: CatalogWorkspace | None = None
        try:
            precheck = await self._precheck(plan, steps, devices, leases)
            if precheck is not None:
                return self._precheck_result(
                    plan,
                    precheck.code,
                    precheck.message,
                    previews=previews,
                    diagnostics=(precheck.message,),
                )
            if steps:
                if self._temp_root is None:
                    return self._precheck_result(
                        plan,
                        "sync_workspace_failed",
                        "sync copy requires a temporary workspace root",
                        previews=previews,
                    )
                workspace = CatalogWorkspace(
                    self._temp_root,
                    max_cache_bytes=self._max_cache_bytes,
                    prefix="syncope-sync-",
                )
                try:
                    await asyncio.to_thread(cleanup_orphan_runs, self._temp_root, prefix="syncope-sync-")
                    await asyncio.to_thread(workspace.start)
                except Exception as exc:
                    return self._precheck_result(
                        plan,
                        "sync_workspace_failed",
                        f"cannot prepare sync workspace: {type(exc).__name__}",
                        previews=previews,
                    )
            self._report(plan, steps, on_progress)
            error: TaskError | None = None
            for index, step in enumerate(steps):
                if is_stopping():
                    break
                action = step.action
                assert action.source is not None
                try:
                    await self._transition(plan.plan_id, index, SyncStepState.PENDING, SyncStepState.RUNNING)
                except Exception as exc:
                    error = TaskError(
                        code="sync_step_conflict",
                        message=f"step {index} is no longer pending: {type(exc).__name__}",
                    )
                    break
                step.state = SyncStepState.RUNNING
                publish_state = _PublishState()
                recheck = await self._precheck_action(
                    action,
                    devices[action.source.device_id],
                    leases[action.source.device_id].device,
                    devices[action.target.device_id],
                    leases[action.target.device_id].device,
                )
                if recheck is not None:
                    step.state = SyncStepState.FAILED
                    step.code = recheck.code
                    error = recheck
                    await self._safe_transition(
                        plan.plan_id, index, SyncStepState.RUNNING, SyncStepState.FAILED, recheck.code
                    )
                    break
                assert workspace is not None
                try:
                    await self._execute_action(
                        action,
                        devices[action.source.device_id],
                        leases[action.source.device_id],
                        devices[action.target.device_id],
                        leases[action.target.device_id],
                        workspace,
                        on_publish=publish_state.mark,
                    )
                    await self._verify_target(
                        action,
                        devices[action.target.device_id],
                        leases[action.target.device_id],
                    )
                    await self._transition(plan.plan_id, index, SyncStepState.RUNNING, SyncStepState.DONE)
                    step.state = SyncStepState.DONE
                except asyncio.CancelledError:
                    state = SyncStepState.UNCERTAIN if publish_state.published else SyncStepState.FAILED
                    step.state = state
                    step.code = "sync_cancelled"
                    await self._safe_transition(
                        plan.plan_id,
                        index,
                        SyncStepState.RUNNING,
                        state,
                        "sync_cancelled",
                    )
                    raise
                except Exception as exc:
                    uncertain = publish_state.published
                    state = SyncStepState.UNCERTAIN if uncertain else SyncStepState.FAILED
                    code = "sync_uncertain" if uncertain else _failure_code(exc)
                    step.state = state
                    step.code = code
                    error = TaskError(
                        code=code,
                        message=f"{type(exc).__name__}: {exc}",
                    )
                    await self._safe_transition(plan.plan_id, index, SyncStepState.RUNNING, state, code)
                    break
                finally:
                    self._report(plan, steps, on_progress)
            if not is_stopping():
                postcheck = await self._postcheck(plan, steps, devices, leases)
                if postcheck is not None and error is None:
                    error = postcheck
            counts = _counts(steps)
            requires_new_plan = (
                error is not None or counts["failed"] > 0 or counts["uncertain"] > 0 or counts["pending"] > 0
            )
            return SyncExecutionResult(
                plan_id=plan.plan_id,
                steps=tuple(steps),
                completed=counts["done"],
                failed=counts["failed"],
                uncertain=counts["uncertain"],
                pending=counts["pending"],
                requires_new_plan=requires_new_plan,
                blocked=bool(plan.blockers),
                delete_previews=previews,
                error=error,
            )
        finally:
            if workspace is not None:
                with contextlib.suppress(BaseException):
                    await asyncio.to_thread(workspace.close)
            for lease in reversed(tuple(leases.values())):
                with contextlib.suppress(BaseException):
                    await lease.aclose()

    async def _acquire_all(
        self,
        plan: FrozenSyncPlan,
    ) -> tuple[dict[DeviceId, Device], dict[DeviceId, TransportLeaseProtocol]]:
        device_ids = {action.target.device_id for action in plan.actions}
        device_ids.update(action.source.device_id for action in plan.actions if action.source is not None)
        devices: dict[DeviceId, Device] = {}
        leases: dict[DeviceId, TransportLeaseProtocol] = {}
        for device_id in sorted(device_ids, key=lambda item: item.value):
            entry = self._registry.get(device_id)
            if not entry.enabled or entry.device is None or entry.config_error is not None:
                raise DeviceNotRunnableError(f"device {device_id.value!r} is not runnable")
            reason = self._transports.unavailable_reason(entry)
            if reason is not None:
                raise DeviceNotRunnableError(f"device {device_id.value!r} is unavailable: {reason}")
            lease = await self._transports.acquire(entry)
            devices[device_id] = entry.device
            leases[device_id] = lease
        plan.validate_for_execution(tuple(devices.values()))
        return devices, leases

    async def _precheck(
        self,
        plan: FrozenSyncPlan,
        steps: list[SyncStep],
        devices: dict[DeviceId, Device],
        leases: dict[DeviceId, TransportLeaseProtocol],
    ) -> TaskError | None:
        if len(plan.actions) != len(steps):
            return TaskError("sync_plan_invalid", "sealed action count changed")
        try:
            stored_steps = await self._list_steps(plan.plan_id)
        except Exception as exc:
            return TaskError("sync_plan_invalid", f"cannot read the step ledger: {type(exc).__name__}")
        if len(stored_steps) != len(plan.actions) or any(
            step.state is not SyncStepState.PENDING for step in stored_steps
        ):
            return TaskError("sync_plan_consumed", "plan steps are not all pending")
        for action in plan.actions:
            if action.kind is not SyncActionKind.COPY or action.source is None:
                return TaskError("sync_plan_invalid", "only COPY actions are executable")
            if action.expected_size is None or action.expected_size > self._max_cache_bytes:
                return TaskError("sync_staging_budget", "action exceeds the staging budget")
            source_transport = leases[action.source.device_id].device
            target_transport = leases[action.target.device_id].device
            try:
                source_entry = await _observe_exact(source_transport, devices[action.source.device_id], action.source)
            except Exception as exc:
                return TaskError("sync_source_unverified", f"source observation failed: {type(exc).__name__}")
            if source_entry is None:
                return TaskError("sync_source_changed", f"source is absent: {action.source.raw_path}")
            expected_modified = action.expected_modified_at
            assert expected_modified is not None
            if source_entry.size != action.expected_size or not _timestamp_matches(
                source_entry.modified_at, expected_modified, devices[action.source.device_id]
            ):
                return TaskError("sync_source_changed", f"source changed: {action.source.raw_path}")
            if action.expected_sha256 is not None:
                try:
                    digest = await _hash_source(source_transport, action.source, source_entry.size)
                except Exception as exc:
                    return TaskError("sync_source_unverified", f"source digest failed: {type(exc).__name__}")
                if digest != action.expected_sha256:
                    return TaskError("sync_source_changed", f"source digest changed: {action.source.raw_path}")
            try:
                target_entry = await _observe_exact(target_transport, devices[action.target.device_id], action.target)
            except Exception as exc:
                return TaskError("sync_target_unverified", f"target observation failed: {type(exc).__name__}")
            if target_entry is not None:
                return TaskError("sync_target_exists", f"target already exists: {action.target.raw_path}")
        return None

    async def _precheck_action(
        self,
        action: SyncAction,
        source_device: Device,
        source_transport: BaseDevice,
        target_device: Device,
        target_transport: BaseDevice,
    ) -> TaskError | None:
        """Re-observe one source and exact target immediately before dispatch."""
        source = action.source
        assert source is not None
        expected_modified_at = action.expected_modified_at
        assert expected_modified_at is not None
        try:
            source_entry = await _observe_exact(source_transport, source_device, source)
        except Exception as exc:
            return TaskError("sync_source_unverified", f"source reobservation failed: {type(exc).__name__}")
        if source_entry is None:
            return TaskError("sync_source_changed", f"source is absent: {source.raw_path}")
        if source_entry.size != action.expected_size or not _timestamp_matches(
            source_entry.modified_at, expected_modified_at, source_device
        ):
            return TaskError("sync_source_changed", f"source changed: {source.raw_path}")
        if action.expected_sha256 is not None:
            try:
                digest = await _hash_source(source_transport, source, source_entry.size)
            except Exception as exc:
                return TaskError("sync_source_unverified", f"source digest failed: {type(exc).__name__}")
            if digest != action.expected_sha256:
                return TaskError("sync_source_changed", f"source digest changed: {source.raw_path}")
        try:
            target_entry = await _observe_exact(target_transport, target_device, action.target)
        except Exception as exc:
            return TaskError("sync_target_unverified", f"target reobservation failed: {type(exc).__name__}")
        if target_entry is not None:
            return TaskError("sync_target_exists", f"target already exists: {action.target.raw_path}")
        return None

    async def _execute_action(
        self,
        action: SyncAction,
        source_device: Device,
        source_lease: TransportLeaseProtocol,
        target_device: Device,
        target_lease: TransportLeaseProtocol,
        workspace: CatalogWorkspace,
        on_publish: Callable[[], None],
    ) -> None:
        if action.kind is not SyncActionKind.COPY or action.source is None:
            raise SyncExecutionError("only COPY actions are executable")
        expected_modified_at = action.expected_modified_at
        assert expected_modified_at is not None
        expected = FilePrecondition(size=action.expected_size or 0, modified_at=expected_modified_at)
        source_transport = source_lease.device
        target_transport = target_lease.device
        if source_device.kind is target_device.kind:
            raise SyncExecutionError("unsupported sync transfer direction")
        self._validate_workspace()
        staged = workspace.new_staging_path(str(action.path.path.value))
        try:
            await workspace.reserve(expected.size)
            try:
                await source_transport.pull(action.source, staged, expected=expected)
                on_publish()
                await target_transport.push(staged, action.target, expected=expected)
            finally:
                await workspace.release(expected.size)
        finally:
            workspace.discard(staged)

    async def _verify_target(
        self,
        action: SyncAction,
        target_device: Device,
        target_lease: TransportLeaseProtocol,
    ) -> None:
        target_transport = target_lease.device
        entry = await _observe_exact(target_transport, target_device, action.target)
        if entry is None:
            raise SyncExecutionError(f"published target is absent: {action.target.raw_path}")
        expected_modified = action.expected_modified_at
        assert expected_modified is not None
        if entry.size != action.expected_size or not _timestamp_matches(
            entry.modified_at, expected_modified, target_device
        ):
            raise SyncExecutionError(f"published target has unexpected facts: {action.target.raw_path}")
        if action.expected_sha256 is not None:
            digest = await _hash_source(target_transport, action.target, entry.size)
            if digest != action.expected_sha256:
                raise SyncExecutionError(f"published target digest differs: {action.target.raw_path}")

    def _validate_workspace(self) -> None:
        """Refuse a staging base inside any configured Windows managed root."""
        if self._temp_root is None:
            raise SyncExecutionError("sync copy requires a temporary workspace root")
        roots = tuple(
            Path(root.raw)
            for entry in self._registry.list()
            if entry.kind is DeviceKind.WINDOWS and entry.device is not None
            for root in entry.roots
        )
        try:
            ensure_outside_roots(self._temp_root, roots)
        except CatalogConfigurationError as exc:
            raise SyncExecutionError("sync workspace must be outside managed Windows roots") from exc

    async def _postcheck(
        self,
        plan: FrozenSyncPlan,
        steps: list[SyncStep],
        devices: dict[DeviceId, Device],
        leases: dict[DeviceId, TransportLeaseProtocol],
    ) -> TaskError | None:
        """Exact targeted verification of every source and target after the loop."""
        for step in steps:
            if step.state is not SyncStepState.DONE:
                continue
            action = step.action
            source = action.source
            assert source is not None
            try:
                source_entry = await _observe_exact(leases[source.device_id].device, devices[source.device_id], source)
                target_entry = await _observe_exact(
                    leases[action.target.device_id].device,
                    devices[action.target.device_id],
                    action.target,
                )
            except Exception as exc:
                return TaskError("sync_postcheck_failed", f"postcheck observation failed: {type(exc).__name__}")
            if source_entry is None or target_entry is None:
                return TaskError("sync_postcheck_failed", f"postcheck object is absent: {action.path.path.value}")
            expected_modified = action.expected_modified_at
            assert expected_modified is not None
            if (
                source_entry.size != action.expected_size
                or not _timestamp_matches(source_entry.modified_at, expected_modified, devices[source.device_id])
                or target_entry.size != action.expected_size
                or not _timestamp_matches(target_entry.modified_at, expected_modified, devices[action.target.device_id])
            ):
                return TaskError("sync_postcheck_failed", f"postcheck facts changed: {action.path.path.value}")
            if action.expected_sha256 is not None:
                source_digest = await _hash_source(leases[source.device_id].device, source, source_entry.size)
                target_digest = await _hash_source(
                    leases[action.target.device_id].device, action.target, target_entry.size
                )
                if source_digest != action.expected_sha256 or target_digest != action.expected_sha256:
                    return TaskError(
                        "sync_postcheck_failed",
                        f"postcheck digest differs: {action.path.path.value}",
                    )
        return None

    async def _transition(
        self,
        plan_id: str,
        index: int,
        expected: SyncStepState,
        updated: SyncStepState,
        code: str | None = None,
    ) -> None:
        async with self._uow_factory() as uow:
            await uow.sync.transition_step(plan_id, index, expected, updated, code=code)
            await uow.commit()

    async def _safe_transition(
        self,
        plan_id: str,
        index: int,
        expected: SyncStepState,
        updated: SyncStepState,
        code: str | None = None,
    ) -> None:
        with contextlib.suppress(Exception):
            await self._transition(plan_id, index, expected, updated, code)

    async def _list_steps(self, plan_id: str) -> tuple[SyncStepRecord, ...]:
        async with self._uow_factory() as uow:
            return await uow.sync.list_steps(plan_id)

    def _precheck_result(
        self,
        plan: FrozenSyncPlan,
        code: str,
        message: str,
        *,
        previews: tuple[str, ...] = (),
        diagnostics: tuple[str, ...] = (),
    ) -> SyncExecutionResult:
        return SyncExecutionResult(
            plan_id=plan.plan_id,
            steps=tuple(SyncStep(action) for action in plan.actions),
            pending=len(plan.actions),
            requires_new_plan=True,
            blocked=bool(plan.blockers),
            delete_previews=previews,
            error=TaskError(code=code, message=message),
            diagnostics=diagnostics,
        )

    def _report(
        self,
        plan: FrozenSyncPlan,
        steps: list[SyncStep],
        on_progress: Callable[[SyncTaskProgress], None] | None,
    ) -> None:
        if on_progress is None:
            return
        counts = _counts(steps)
        on_progress(
            SyncTaskProgress(
                actions_total=len(plan.actions),
                completed=counts["done"],
                failed=counts["failed"],
                uncertain=counts["uncertain"],
                conflicts=len(plan.conflicts),
            )
        )


def _timestamp_matches(actual: datetime, expected: datetime, device: Device) -> bool:
    if device.kind is DeviceKind.WINDOWS:
        return actual.astimezone(UTC) == expected.astimezone(UTC)
    return int(actual.timestamp()) == int(expected.timestamp())


def _counts(steps: list[SyncStep]) -> dict[str, int]:
    return {
        "done": sum(step.state is SyncStepState.DONE for step in steps),
        "failed": sum(step.state is SyncStepState.FAILED for step in steps),
        "uncertain": sum(step.state is SyncStepState.UNCERTAIN for step in steps),
        "pending": sum(step.state is SyncStepState.PENDING for step in steps),
    }


def _failure_code(exc: Exception) -> str:
    name = type(exc).__name__.casefold()
    if "alreadyexists" in name:
        return "sync_target_exists"
    if "precondition" in name or "notfound" in name:
        return "sync_source_changed"
    if "unsafe" in name or "symlink" in name:
        return "sync_unsafe_path"
    if "unsupported" in name:
        return "sync_unsupported"
    return "sync_copy_failed"


async def _observe_exact(
    transport: BaseDevice,
    device: Device,
    location: DeviceLocation,
) -> TrackSnapshot | None:
    result = await transport.take_snapshot_for((location,))
    snapshot = result.snapshot
    if (
        snapshot.device_id != device.device_id
        or snapshot.kind is not device.kind
        or snapshot.scope_kind is not SnapshotScopeKind.LOCATIONS
        or snapshot.excluded
        or not snapshot.complete
        or result.issues
    ):
        raise SyncExecutionError("targeted observation did not prove exact coverage")
    raw_location = device_path(device.kind, location.raw_path)
    if any(raw_location.is_relative_to(device_path(device.kind, root.raw)) for root in device.excluded):
        raise SyncExecutionError("targeted observation requested an excluded location")
    requested = {path_key(device.kind, location.raw_path)}
    if {path_key(device.kind, raw) for raw in snapshot.scope} != requested:
        raise SyncExecutionError("targeted observation covered a different location set")
    if len(snapshot.entries) > 1:
        raise SyncExecutionError("targeted observation returned duplicate entries")
    if snapshot.entries and path_key(device.kind, snapshot.entries[0].location.raw_path) != next(iter(requested)):
        raise SyncExecutionError("targeted observation returned a different location")
    return snapshot.entries[0] if snapshot.entries else None


async def _hash_source(transport: BaseDevice, location: DeviceLocation, size: int) -> str:
    digest = hashlib.sha256()
    offset = 0
    while offset < size:
        wanted = min(_HASH_CHUNK, size - offset)
        chunk = await transport.read_slice(location, offset, wanted)
        if len(chunk) != wanted:
            raise SyncExecutionError("short source read while hashing")
        digest.update(chunk)
        offset += len(chunk)
    return digest.hexdigest()


__all__ = [
    "SyncExecutionError",
    "SyncExecutionResult",
    "SyncExecutor",
    "SyncStep",
    "SyncStepState",
]
