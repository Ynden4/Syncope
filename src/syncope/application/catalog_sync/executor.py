"""Fail-stop create-only execution of a sealed synchronization plan (ADR-0030).

The executor validates the sealed plan and ledger before the first mutation.
Every action then moves through the durable CAS ledger `pending -> running ->
done|failed|uncertain`; there is no retry and no delete. Each action is guarded
by its own exact source/target precheck immediately before dispatch. A failure
leaves the remaining steps pending and requires a new plan.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
from collections.abc import Awaitable, Callable
from pathlib import Path

from syncope.application.catalog_sync.codec import unpromoted_delete_previews
from syncope.application.catalog_sync.delete_executor import SyncDeleteExecutor
from syncope.application.catalog_sync.errors import (
    SyncDeleteFailedError,
    SyncDeleteUncertainError,
    SyncExecutionError,
)
from syncope.application.catalog_sync.executor_support import (
    SyncDeleteStep,
    SyncExecutionResult,
    SyncStep,
    _counts,
    _failure_code,
    _hash_source,
    _observe_exact,
    _PublishState,
    _timestamp_matches,
)
from syncope.application.catalog_sync.ports import (
    StoredSyncPlan,
    SyncRecoveryObservation,
    SyncStepRecord,
    SyncStepState,
    SyncWorkspaceFactory,
    SyncWorkspaceProtocol,
)
from syncope.application.devices.ports import (
    DeviceRegistryProtocol,
    DeviceTransportProviderProtocol,
    TransportLeaseProtocol,
)
from syncope.application.dto.sync import SyncApplyOutcome
from syncope.application.dto.tasks import SyncTaskProgress, TaskError, TaskId
from syncope.application.errors import CatalogConfigurationError, DeviceNotRunnableError
from syncope.application.evidence import HashingBudget
from syncope.application.tasks.ports import TaskUnitOfWorkFactory
from syncope.domain.devices.models import Device, DeviceId, DeviceKind
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.sync.models import FrozenSyncPlan, SyncAction, SyncActionKind

_HASH_CHUNK = 1024 * 1024
_STEP_LEDGER_ENABLED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "syncope_sync_step_ledger_enabled", default=True
)

type StepObserver = Callable[[int, SyncStepState, str | None], Awaitable[None]]


class SyncExecutor:
    """Create-only executor over the existing device ports and step ledger."""

    def __init__(
        self,
        registry: DeviceRegistryProtocol,
        transports: DeviceTransportProviderProtocol,
        uow_factory: TaskUnitOfWorkFactory,
        *,
        workspace_factory: SyncWorkspaceFactory | None = None,
    ) -> None:
        self._registry = registry
        self._transports = transports
        self._uow_factory = uow_factory
        self._workspace_factory = workspace_factory
        self._delete_executor = SyncDeleteExecutor()

    async def apply(
        self,
        stored: StoredSyncPlan,
        *,
        task_id: TaskId,
        on_progress: Callable[[SyncTaskProgress], None] | None = None,
        is_stopping: Callable[[], bool] = lambda: False,
    ) -> SyncApplyOutcome:
        """Manager-facing apply; never raises for a normal failed/uncertain step."""
        if stored.plan.delete_actions:
            fresh = await self._fresh_stored_plan(stored.plan.plan_id)
            if (
                fresh is None
                or fresh.apply_task_id != task_id
                or fresh.plan.plan_fingerprint != stored.plan.plan_fingerprint
            ):
                precheck = self._precheck_result(
                    stored.plan,
                    "sync_delete_unclaimed",
                    "the persisted DELETE plan claim does not belong to this task",
                )
                return SyncApplyOutcome(
                    delete_previews=precheck.delete_previews,
                    error=precheck.error,
                    requires_new_plan=True,
                )
            stored = fresh
        result = await self.execute(
            stored.plan,
            task_id=task_id,
            claimed_apply_task_id=stored.apply_task_id,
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
        claimed_apply_task_id: TaskId | None = None,
        on_progress: Callable[[SyncTaskProgress], None] | None = None,
        is_stopping: Callable[[], bool] = lambda: False,
        persist_steps: bool = True,
        on_step: StepObserver | None = None,
    ) -> SyncExecutionResult:
        """Execute a plan under the shared sync ledger or a caller-owned ledger.

        Full sync owns its own `full_sync_actions` journal and therefore runs the
        same validated copy loop with `persist_steps=False`.
        """
        token = _STEP_LEDGER_ENABLED.set(persist_steps)
        try:
            return await self._execute(
                plan,
                task_id=task_id,
                claimed_apply_task_id=claimed_apply_task_id,
                on_progress=on_progress,
                is_stopping=is_stopping,
                on_step=on_step,
            )
        finally:
            _STEP_LEDGER_ENABLED.reset(token)

    async def _execute(
        self,
        plan: FrozenSyncPlan,
        *,
        task_id: TaskId,
        claimed_apply_task_id: TaskId | None = None,
        on_progress: Callable[[SyncTaskProgress], None] | None = None,
        is_stopping: Callable[[], bool] = lambda: False,
        on_step: StepObserver | None = None,
    ) -> SyncExecutionResult:
        """Validate the plan and ledger, then execute COPY and DELETE without retry."""
        if plan.delete_actions and claimed_apply_task_id != task_id:
            return self._precheck_result(
                plan,
                "sync_delete_unclaimed",
                "DELETE actions require the claimed apply task that owns this plan",
            )
        if plan.blockers:
            return self._precheck_result(plan, "sync_plan_blocked", "plan has global blockers")
        steps = [SyncStep(action) for action in plan.actions]
        delete_steps = [SyncDeleteStep(delete) for delete in plan.delete_actions]
        previews = tuple(
            f"{preview.path.slot}/{preview.path.path.value}" for preview in unpromoted_delete_previews(plan)
        )
        if not plan.actions and not plan.delete_actions:
            self._report(plan, steps, delete_steps, on_progress)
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
        workspace: SyncWorkspaceProtocol | None = (
            self._workspace_factory() if steps and self._workspace_factory else None
        )
        hashing = HashingBudget()
        try:
            precheck = await self._validate_plan(plan, steps, delete_steps, workspace=workspace)
            if precheck is not None:
                return self._precheck_result(
                    plan,
                    precheck.code,
                    precheck.message,
                    previews=previews,
                    diagnostics=(precheck.message,),
                )
            for delete in plan.delete_actions:
                preflight_error = await self._delete_executor.precheck(
                    delete,
                    plan,
                    devices[delete.leader_device_id],
                    leases[delete.leader_device_id].device,
                    devices[delete.target.location.device_id],
                    leases[delete.target.location.device_id].device,
                    budget=hashing,
                )
                if preflight_error is not None:
                    return self._precheck_result(
                        plan,
                        preflight_error.code,
                        preflight_error.message,
                        previews=previews,
                        diagnostics=(preflight_error.message,),
                    )
            if steps:
                if workspace is None:
                    return self._precheck_result(
                        plan,
                        "sync_workspace_failed",
                        "sync copy requires a temporary workspace root",
                        previews=previews,
                    )
                try:
                    await workspace.cleanup_orphan_runs()
                    await workspace.start()
                except Exception as exc:
                    return self._precheck_result(
                        plan,
                        "sync_workspace_failed",
                        f"cannot prepare sync workspace: {type(exc).__name__}",
                        previews=previews,
                    )
            self._report(plan, steps, delete_steps, on_progress)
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
                if on_step is not None:
                    await on_step(index, SyncStepState.RUNNING, None)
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
                    if on_step is not None:
                        await on_step(index, SyncStepState.FAILED, recheck.code)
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
                    if on_step is not None:
                        await on_step(index, SyncStepState.DONE, None)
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
                    if on_step is not None:
                        await on_step(index, state, "sync_cancelled")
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
                    if on_step is not None:
                        await on_step(index, state, code)
                    break
                finally:
                    self._report(plan, steps, delete_steps, on_progress)
            delete_error: TaskError | None = None
            if error is None and not is_stopping():
                for offset, delete_step in enumerate(delete_steps):
                    if is_stopping():
                        break
                    index = len(steps) + offset
                    delete = delete_step.delete
                    try:
                        await self._transition(plan.plan_id, index, SyncStepState.PENDING, SyncStepState.RUNNING)
                    except Exception as exc:
                        delete_error = TaskError(
                            code="sync_step_conflict",
                            message=f"delete step {index} is no longer pending: {type(exc).__name__}",
                        )
                        break
                    delete_step.state = SyncStepState.RUNNING
                    recheck = await self._delete_executor.precheck(
                        delete,
                        plan,
                        devices[delete.leader_device_id],
                        leases[delete.leader_device_id].device,
                        devices[delete.target.location.device_id],
                        leases[delete.target.location.device_id].device,
                        budget=hashing,
                    )
                    if recheck is not None:
                        delete_step.state = SyncStepState.FAILED
                        delete_step.code = recheck.code
                        delete_error = recheck
                        await self._safe_transition(
                            plan.plan_id,
                            index,
                            SyncStepState.RUNNING,
                            SyncStepState.FAILED,
                            recheck.code,
                        )
                        break
                    try:
                        await self._delete_executor.dispatch(
                            delete,
                            leases[delete.target.location.device_id].device,
                        )
                    except SyncDeleteFailedError as exc:
                        delete_step.state = SyncStepState.FAILED
                        delete_step.code = "sync_delete_failed"
                        delete_error = TaskError("sync_delete_failed", str(exc))
                        await self._safe_transition(
                            plan.plan_id,
                            index,
                            SyncStepState.RUNNING,
                            SyncStepState.FAILED,
                            "sync_delete_failed",
                        )
                        break
                    except SyncDeleteUncertainError as exc:
                        delete_step.state = SyncStepState.UNCERTAIN
                        delete_step.code = "sync_delete_uncertain"
                        delete_error = TaskError("sync_delete_uncertain", str(exc))
                        await self._safe_transition(
                            plan.plan_id,
                            index,
                            SyncStepState.RUNNING,
                            SyncStepState.UNCERTAIN,
                            "sync_delete_uncertain",
                        )
                        break
                    except asyncio.CancelledError:
                        delete_step.state = SyncStepState.UNCERTAIN
                        delete_step.code = "sync_cancelled"
                        await self._safe_transition(
                            plan.plan_id,
                            index,
                            SyncStepState.RUNNING,
                            SyncStepState.UNCERTAIN,
                            "sync_cancelled",
                        )
                        raise
                    observation = await self._delete_executor.observe(
                        delete,
                        devices[delete.target.location.device_id],
                        leases[delete.target.location.device_id].device,
                    )
                    delete_step.observation = observation
                    if observation is not SyncRecoveryObservation.ABSENT_NOW:
                        delete_step.state = SyncStepState.UNCERTAIN
                        delete_step.code = "sync_delete_uncertain"
                        delete_error = TaskError(
                            "sync_delete_uncertain",
                            "delete postcheck did not prove exact absence",
                        )
                        await self._safe_transition(
                            plan.plan_id,
                            index,
                            SyncStepState.RUNNING,
                            SyncStepState.UNCERTAIN,
                            "sync_delete_uncertain",
                        )
                        break
                    await self._transition(plan.plan_id, index, SyncStepState.RUNNING, SyncStepState.DONE)
                    delete_step.state = SyncStepState.DONE
                    self._report(plan, steps, delete_steps, on_progress)
                if delete_error is not None and error is None:
                    error = delete_error
            if not is_stopping():
                postcheck = await self._postcheck(steps, delete_steps, devices, leases)
                if postcheck is not None and error is None:
                    error = postcheck
            counts = _counts(steps, delete_steps)
            requires_new_plan = (
                error is not None or counts["failed"] > 0 or counts["uncertain"] > 0 or counts["pending"] > 0
            )
            return SyncExecutionResult(
                plan_id=plan.plan_id,
                steps=tuple(steps),
                delete_steps=tuple(delete_steps),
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
                    await workspace.close()
            for lease in reversed(tuple(leases.values())):
                with contextlib.suppress(BaseException):
                    await lease.aclose()

    async def _acquire_all(
        self,
        plan: FrozenSyncPlan,
    ) -> tuple[dict[DeviceId, Device], dict[DeviceId, TransportLeaseProtocol]]:
        device_ids = {action.target.device_id for action in plan.actions}
        device_ids.update(action.source.device_id for action in plan.actions if action.source is not None)
        device_ids.update(delete.target.location.device_id for delete in plan.delete_actions)
        device_ids.update(delete.leader_device_id for delete in plan.delete_actions)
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

    async def _validate_plan(
        self,
        plan: FrozenSyncPlan,
        steps: list[SyncStep],
        delete_steps: list[SyncDeleteStep] | None = None,
        *,
        workspace: SyncWorkspaceProtocol | None = None,
    ) -> TaskError | None:
        """Validate the sealed plan and step ledger without transport I/O."""
        if delete_steps is None:
            delete_steps = [SyncDeleteStep(delete) for delete in plan.delete_actions]
        if len(plan.actions) != len(steps) or len(plan.delete_actions) != len(delete_steps):
            return TaskError("sync_plan_invalid", "sealed action count changed")
        try:
            stored_steps = await self._list_steps(plan.plan_id)
        except Exception as exc:
            return TaskError("sync_plan_invalid", f"cannot read the step ledger: {type(exc).__name__}")
        if len(stored_steps) != plan.ledger_action_count or any(
            step.state is not SyncStepState.PENDING for step in stored_steps
        ):
            return TaskError("sync_plan_consumed", "plan steps are not all pending")
        if any(step.action_index != index for index, step in enumerate(stored_steps)):
            return TaskError("sync_plan_invalid", "step ledger indices are not contiguous")
        budget = None if workspace is None else workspace.max_cache_bytes
        for action in plan.actions:
            if action.kind is not SyncActionKind.COPY or action.source is None:
                return TaskError("sync_plan_invalid", "only COPY actions are executable")
            if action.expected_size is None:
                return TaskError("sync_staging_budget", "action exceeds the staging budget")
            if budget is not None and action.expected_size > budget:
                return TaskError("sync_staging_budget", "action exceeds the staging budget")
        if budget is not None:
            for delete in plan.delete_actions:
                if delete.target.size > budget:
                    return TaskError("sync_staging_budget", "delete target exceeds the hashing budget")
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
        workspace: SyncWorkspaceProtocol,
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
        self._validate_workspace(workspace)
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

    def _validate_workspace(self, workspace: SyncWorkspaceProtocol) -> None:
        """Refuse a staging base inside any configured Windows managed root."""
        roots = tuple(
            Path(root.raw)
            for entry in self._registry.list()
            if entry.kind is DeviceKind.WINDOWS and entry.device is not None
            for root in entry.roots
        )
        try:
            workspace.ensure_outside_roots(roots)
        except CatalogConfigurationError as exc:
            raise SyncExecutionError("sync workspace must be outside managed Windows roots") from exc

    async def _postcheck(
        self,
        steps: list[SyncStep],
        delete_steps: list[SyncDeleteStep],
        devices: dict[DeviceId, Device],
        leases: dict[DeviceId, TransportLeaseProtocol],
    ) -> TaskError | None:
        """Exact target facts verification after the loop; no source re-read or re-hash."""
        for step in steps:
            if step.state is not SyncStepState.DONE:
                continue
            action = step.action
            try:
                target_entry = await _observe_exact(
                    leases[action.target.device_id].device,
                    devices[action.target.device_id],
                    action.target,
                )
            except Exception as exc:
                return TaskError("sync_postcheck_failed", f"postcheck observation failed: {type(exc).__name__}")
            if target_entry is None:
                return TaskError("sync_postcheck_failed", f"postcheck object is absent: {action.path.path.value}")
            expected_modified = action.expected_modified_at
            assert expected_modified is not None
            if target_entry.size != action.expected_size or not _timestamp_matches(
                target_entry.modified_at, expected_modified, devices[action.target.device_id]
            ):
                return TaskError("sync_postcheck_failed", f"postcheck facts changed: {action.path.path.value}")
        for delete_step in delete_steps:
            if delete_step.state is not SyncStepState.DONE:
                continue
            delete = delete_step.delete
            observation = await self._delete_executor.observe(
                delete,
                devices[delete.target.location.device_id],
                leases[delete.target.location.device_id].device,
            )
            delete_step.observation = observation
            if observation is not SyncRecoveryObservation.ABSENT_NOW:
                return TaskError(
                    "sync_postcheck_failed", f"postcheck delete target is still present: {delete.path.path.value}"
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
        if not _STEP_LEDGER_ENABLED.get():
            return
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

    async def _fresh_stored_plan(self, plan_id: str) -> StoredSyncPlan | None:
        async with self._uow_factory() as uow:
            return await uow.sync.get(plan_id)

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
        delete_steps = tuple(SyncDeleteStep(delete) for delete in plan.delete_actions)
        return SyncExecutionResult(
            plan_id=plan.plan_id,
            steps=tuple(SyncStep(action) for action in plan.actions),
            delete_steps=delete_steps,
            pending=plan.ledger_action_count,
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
        delete_steps: list[SyncDeleteStep],
        on_progress: Callable[[SyncTaskProgress], None] | None,
    ) -> None:
        if on_progress is None:
            return
        counts = _counts(steps, delete_steps)
        on_progress(
            SyncTaskProgress(
                actions_total=plan.ledger_action_count,
                completed=counts["done"],
                failed=counts["failed"],
                uncertain=counts["uncertain"],
                conflicts=len(plan.conflicts),
                deletes_total=len(delete_steps),
                deletes_completed=sum(step.state is SyncStepState.DONE for step in delete_steps),
                deletes_failed=sum(step.state is SyncStepState.FAILED for step in delete_steps),
                deletes_uncertain=sum(step.state is SyncStepState.UNCERTAIN for step in delete_steps),
            )
        )


__all__ = [
    "SyncDeleteStep",
    "SyncExecutionResult",
    "SyncExecutor",
    "SyncStep",
    "SyncStepState",
]
