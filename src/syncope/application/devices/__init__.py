"""Device registry, catalog and transport ports (ADR-0026)."""

from syncope.application.devices.ports import (
    DeviceRegistryProtocol,
    DeviceTransportProviderProtocol,
    ExecutorOwnershipProtocol,
    TransportLeaseProtocol,
)
from syncope.application.devices.service import DeviceCatalogService

__all__ = [
    "DeviceCatalogService",
    "DeviceRegistryProtocol",
    "DeviceTransportProviderProtocol",
    "ExecutorOwnershipProtocol",
    "TransportLeaseProtocol",
]
