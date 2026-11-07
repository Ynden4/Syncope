"""Canonical-location resolver backed by device descriptors."""

from collections.abc import Sequence

from syncope.db._paths import location_keys
from syncope.domain.devices.models import Device
from syncope.domain.paths.models import CanonicalPath, DeviceLocation
from syncope.domain.paths.normalize import to_locations


class DeviceLocationResolver:
    """Resolve a canonical path through every configured device root."""

    def __init__(self, devices: Sequence[Device]) -> None:
        self._devices = tuple(devices)

    def locations_for(self, canonical: CanonicalPath) -> Sequence[DeviceLocation]:
        unique: dict[tuple[str, str], DeviceLocation] = {}
        for device in self._devices:
            for location in to_locations(canonical, device):
                keys = location_keys(location)
                unique.setdefault((location.device_id.value, keys.path_key), location)
        return tuple(unique.values())
