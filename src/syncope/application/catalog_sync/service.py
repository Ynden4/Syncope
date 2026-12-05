"""Application facade for two-device dry synchronization planning."""

from __future__ import annotations

from syncope.application.catalog_sync.planner import SyncPlanner, SyncPlanningError, snapshot_fingerprint
from syncope.application.catalog_sync.ports import LegacySyncSnapshotProviderProtocol
from syncope.application.catalog_sync.scope_planner import ScopeSnapshotProvider, plan_scope
from syncope.application.catalog_sync.scope_projection import plan_to_dict
from syncope.application.devices.ports import (
    DeviceRegistryProtocol,
    DeviceTransportProviderProtocol,
)
from syncope.domain.devices.models import Device, DeviceId
from syncope.domain.snapshots.models import DeviceSnapshot
from syncope.domain.sync.models import SyncPlan


class TransportSnapshotProvider(LegacySyncSnapshotProviderProtocol):
    """Acquire one transport for each requested snapshot and close it promptly."""

    def __init__(self, registry: DeviceRegistryProtocol, transports: DeviceTransportProviderProtocol) -> None:
        self._registry = registry
        self._transports = transports

    async def snapshot(self, device_id: DeviceId) -> tuple[Device, DeviceSnapshot]:
        entry = self._registry.get(device_id)
        if not entry.enabled or entry.device is None or entry.config_error is not None:
            raise SyncPlanningError(f"device {device_id.value!r} is not runnable")
        reason = self._transports.unavailable_reason(entry)
        if reason is not None:
            raise SyncPlanningError(f"device {device_id.value!r} is unavailable: {reason}")
        lease = await self._transports.acquire(entry)
        try:
            result = await lease.device.take_snapshot()
            return entry.device, result.snapshot
        finally:
            await lease.aclose()


class SyncService:
    """Application facade for a two-device dry plan."""

    def __init__(
        self,
        registry: DeviceRegistryProtocol,
        transports: DeviceTransportProviderProtocol,
        planner: SyncPlanner,
    ) -> None:
        self._registry = registry
        self._transports = transports
        self._planner = planner

    async def plan(
        self,
        left_device_id: DeviceId,
        right_device_id: DeviceId,
        *,
        slot: str | None = None,
    ) -> SyncPlan:
        if left_device_id == right_device_id:
            raise SyncPlanningError("sync requires two different devices")
        provider = TransportSnapshotProvider(self._registry, self._transports)
        left_device, left_snapshot = await provider.snapshot(left_device_id)
        right_device, right_snapshot = await provider.snapshot(right_device_id)
        return self._planner.plan(
            left_snapshot,
            right_snapshot,
            left_device,
            right_device,
            scope_slot=slot,
        )


__all__ = [
    "ScopeSnapshotProvider",
    "SyncPlanner",
    "SyncPlanningError",
    "SyncService",
    "TransportSnapshotProvider",
    "plan_scope",
    "plan_to_dict",
    "snapshot_fingerprint",
]
