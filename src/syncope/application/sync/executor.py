"""Fail-stop execution of a sealed synchronization plan."""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from syncope.application.devices.ports import DeviceRegistryProtocol, DeviceTransportProviderProtocol
from syncope.application.errors import DeviceNotRunnableError
from syncope.domain.devices.models import Device, DeviceId, DeviceKind
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.sync.models import FrozenSyncPlan, SyncAction, SyncActionKind


class SyncStepState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


@dataclass(slots=True)
class SyncStep:
    """Runtime state of one planned action."""

    action: SyncAction
    state: SyncStepState = SyncStepState.PENDING
    error: str | None = None


@dataclass(frozen=True, slots=True)
class SyncExecutionResult:
    """Fail-stop result. Steps after the first failure remain pending."""

    plan_id: str
    steps: tuple[SyncStep, ...]
    completed: bool
    requires_replan: bool


class SyncExecutionError(RuntimeError):
    """A physical action could not be completed safely."""


class SyncExecutor:
    """Execute COPY, DELETE and SKIP using the existing device ports."""

    def __init__(
        self,
        registry: DeviceRegistryProtocol,
        transports: DeviceTransportProviderProtocol,
        *,
        temp_root: Path | None = None,
    ) -> None:
        self._registry = registry
        self._transports = transports
        self._temp_root = temp_root

    async def execute(self, plan: FrozenSyncPlan) -> SyncExecutionResult:
        if plan.conflicts:
            raise SyncExecutionError("unresolved conflicts prevent execution")
        device_ids = {
            location.device_id
            for action in plan.actions
            for location in (action.target, action.source)
            if location is not None
        }
        descriptors = []
        for device_id in sorted(device_ids, key=lambda item: item.value):
            entry = self._registry.get(device_id)
            if entry.device is None:
                raise SyncExecutionError(f"device {device_id.value!r} has no usable descriptor")
            descriptors.append(entry.device)
        plan.validate_for_execution(descriptors)
        steps = [SyncStep(action) for action in plan.actions]
        leases: dict[DeviceId, object] = {}
        devices: dict[DeviceId, Device] = {}
        try:
            for step in steps:
                if step.action.kind is SyncActionKind.SKIP:
                    step.state = SyncStepState.DONE
                    continue
                action = step.action
                step.state = SyncStepState.RUNNING
                try:
                    target_device, target_transport = await self._acquire(action.target.device_id, leases, devices)
                    source_device = None
                    source_transport = None
                    if action.source is not None:
                        source_device, source_transport = await self._acquire(action.source.device_id, leases, devices)
                    await self._execute_action(
                        action,
                        target_device,
                        target_transport,
                        source_device,
                        source_transport,
                    )
                    await self._verify(action, target_transport)
                    step.state = SyncStepState.DONE
                except BaseException as exc:
                    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                        raise
                    step.error = str(exc)
                    step.state = (
                        SyncStepState.UNCERTAIN
                        if "uncertain" in type(exc).__name__.casefold()
                        else SyncStepState.FAILED
                    )
                    break
        finally:
            for lease in reversed(tuple(leases.values())):
                await lease.aclose()  # type: ignore[attr-defined]
        requires_replan = any(step.state in (SyncStepState.FAILED, SyncStepState.UNCERTAIN) for step in steps)
        return SyncExecutionResult(
            plan_id=plan.plan_id,
            steps=tuple(steps),
            completed=not requires_replan and all(step.state is SyncStepState.DONE for step in steps),
            requires_replan=requires_replan,
        )

    async def _acquire(self, device_id: DeviceId, leases: dict[DeviceId, object], devices: dict[DeviceId, Device]) -> tuple[Device, object]:
        if device_id in leases:
            return devices[device_id], leases[device_id]
        entry = self._registry.get(device_id)
        if not entry.enabled or entry.device is None or entry.config_error is not None:
            raise DeviceNotRunnableError(f"device {device_id.value!r} is not runnable")
        reason = self._transports.unavailable_reason(entry)
        if reason is not None:
            raise DeviceNotRunnableError(f"device {device_id.value!r} is unavailable: {reason}")
        lease = await self._transports.acquire(entry)
        leases[device_id] = lease
        devices[device_id] = entry.device
        return entry.device, lease

    async def _execute_action(
        self,
        action: SyncAction,
        target_device: Device,
        target_lease: object,
        source_device: Device | None,
        source_lease: object | None,
    ) -> None:
        expected = FilePrecondition(action.expected_size or 0, action.expected_modified_at)  # type: ignore[arg-type]
        target = target_lease.device  # type: ignore[attr-defined]
        if action.kind is SyncActionKind.DELETE:
            await target.remove(action.target, expected=expected)
            return
        if action.kind is not SyncActionKind.COPY or action.source is None or source_lease is None:
            raise SyncExecutionError("invalid executable sync action")
        source = source_lease.device  # type: ignore[attr-defined]
        if source_device is not None and source_device.kind is DeviceKind.WINDOWS and target_device.kind is DeviceKind.ANDROID:
            await target.push(Path(action.source.raw_path), action.target, expected=expected)
            return
        if source_device is not None and source_device.kind is DeviceKind.ANDROID and target_device.kind is DeviceKind.WINDOWS:
            if self._temp_root is None:
                raise SyncExecutionError("Android to Windows copy requires a temporary root")
            self._temp_root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="syncope-sync-", dir=self._temp_root) as staging:
                staged = Path(staging) / "payload"
                await source.pull(action.source, staged, expected=expected)
                await target.push(staged, action.target, expected=expected)
            return
        raise SyncExecutionError("unsupported sync transfer direction")

    async def _verify(self, action: SyncAction, target_lease: object) -> None:
        target = target_lease.device  # type: ignore[attr-defined]
        result = await target.take_snapshot_for([action.target])
        present = bool(result.snapshot.entries)
        if action.kind is SyncActionKind.DELETE and present:
            raise SyncExecutionError("delete verification found the target still present")
        if action.kind is SyncActionKind.COPY and not present:
            raise SyncExecutionError("copy verification did not find the target")
        if action.kind is SyncActionKind.COPY:
            entry = result.snapshot.entries[0]
            if entry.size != action.expected_size or entry.modified_at != action.expected_modified_at:
                raise SyncExecutionError("copy verification found unexpected target facts")

__all__ = ["SyncExecutionError", "SyncExecutionResult", "SyncExecutor", "SyncStep", "SyncStepState"]
