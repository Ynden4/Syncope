"""Application contracts consumed by dry synchronization."""

from __future__ import annotations

from typing import Protocol

from syncope.domain.devices.models import Device, DeviceId
from syncope.domain.snapshots.models import DeviceSnapshot
from syncope.domain.sync.models import SyncPlan


class SyncSnapshotProviderProtocol(Protocol):
    """Read-only snapshot source for one configured device."""

    async def snapshot(self, device_id: DeviceId) -> tuple[Device, DeviceSnapshot]:
        ...


class SyncPlannerProtocol(Protocol):
    """Pure planner contract."""

    def plan(self, left: DeviceSnapshot, right: DeviceSnapshot, left_device: Device, right_device: Device) -> SyncPlan:
        ...


class SyncPlanRepositoryProtocol(Protocol):
    """Persistence boundary for immutable plans."""

    async def save(self, plan: SyncPlan) -> None:
        ...

    async def get(self, plan_id: str) -> SyncPlan:
        ...
