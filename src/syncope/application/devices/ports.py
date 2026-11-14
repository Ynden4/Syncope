"""Application ports for the device registry and lazy transports (ADR-0026).

Application depends only on these contracts and on the domain; concrete
Windows/ADB adapters are created in the composition root.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from syncope.application.dto.devices import DeviceEntry
from syncope.domain.devices.models import DeviceId

if TYPE_CHECKING:
    from syncope.domain.devices.ports import BaseDevice


class DeviceRegistryProtocol(Protocol):
    """Read-only, configuration-backed registry. YAML is the source of truth."""

    def list(self) -> tuple[DeviceEntry, ...]:
        """All configured devices, including disabled ones, in configuration order."""
        ...

    def get(self, device_id: DeviceId) -> DeviceEntry:
        """One entry; raises `UnknownDeviceError` for an unknown id."""
        ...


class TransportLeaseProtocol(Protocol):
    """A lazily created transport plus its owned resources."""

    @property
    def device(self) -> BaseDevice:
        """The transport used for one operation."""
        ...

    async def aclose(self) -> None:
        """Release transport-owned resources; never called twice."""
        ...


class DeviceTransportProviderProtocol(Protocol):
    """Creates transports by device id, never by fixed pc/phone names."""

    def unavailable_reason(self, entry: DeviceEntry) -> str | None:
        """Why the entry cannot run here, or `None`. No transport I/O is performed."""
        ...

    async def acquire(self, entry: DeviceEntry) -> TransportLeaseProtocol:
        """Create the transport lazily for an allowed scan; failures are typed errors."""
        ...


class ExecutorOwnershipProtocol(Protocol):
    """Single-executor ownership of one database; the lock is an adapter detail."""

    def acquire(self) -> None:
        """Take ownership or raise `ExecutorBusyError`. Never blocks."""
        ...

    def release(self) -> None:
        """Release ownership; safe to call repeatedly."""
        ...
