"""Read-only device catalog: registry cards plus historical scan summaries (ADR-0026).

Listing never starts ADB or walks a disk. Availability is `unknown` until an
operation runs; the last error is a historical observation from the journal.
"""

from __future__ import annotations

from syncope.application.devices.ports import DeviceRegistryProtocol, DeviceTransportProviderProtocol
from syncope.application.dto.devices import DeviceCard, DeviceEntry
from syncope.application.tasks.ports import TaskUnitOfWorkFactory
from syncope.domain.devices.models import DeviceId


class DeviceCatalogService:
    """Builds device cards without touching any transport."""

    def __init__(
        self,
        registry: DeviceRegistryProtocol,
        transports: DeviceTransportProviderProtocol,
        uow_factory: TaskUnitOfWorkFactory,
    ) -> None:
        self._registry = registry
        self._transports = transports
        self._uow_factory = uow_factory

    async def list_devices(self) -> tuple[DeviceCard, ...]:
        """All configured devices, including disabled ones."""
        entries = self._registry.list()
        async with self._uow_factory() as uow:
            cards = []
            for entry in entries:
                reason = self._unavailable_reason(entry)
                cards.append(
                    DeviceCard(
                        entry=entry,
                        runnable=reason is None,
                        unavailable_reason=reason,
                        last_scan=await uow.tasks.latest_for_device(entry.device_id),
                    )
                )
        return tuple(cards)

    async def show_device(self, device_id: DeviceId) -> DeviceCard:
        """One device card; unknown ids raise `UnknownDeviceError`."""
        entry = self._registry.get(device_id)
        reason = self._unavailable_reason(entry)
        async with self._uow_factory() as uow:
            last_scan = await uow.tasks.latest_for_device(device_id)
        return DeviceCard(entry=entry, runnable=reason is None, unavailable_reason=reason, last_scan=last_scan)

    def _unavailable_reason(self, entry: DeviceEntry) -> str | None:
        if not entry.enabled:
            return "device is disabled"
        if entry.config_error is not None:
            return entry.config_error
        return self._transports.unavailable_reason(entry)
