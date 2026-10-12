from dataclasses import dataclass
from pathlib import PurePath

from syncope.domain.devices.models import DeviceId


@dataclass(frozen=True, slots=True)
class DeviceLocation:
    """Raw location of a file on a concrete device."""

    device_id: DeviceId
    raw_path: str


@dataclass(slots=True, frozen=True)
class RelativePath:
    """Library-relative path, independent of a device's file layout."""

    value: PurePath
