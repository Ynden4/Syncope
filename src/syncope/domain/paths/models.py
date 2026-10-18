"""Domain value objects for device and library paths (ADR-0007)."""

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
    """Path within a library slot, independent of a device's file layout."""

    value: PurePath


@dataclass(frozen=True, slots=True)
class CanonicalPath:
    """Canonical identity of a file in the library: a slot plus the path within it.

    Roots sharing a slot mirror the same section (ADR-0007). Resolution of
    identical relative paths across different slots is an open design point and
    is intentionally not handled here yet.
    """

    slot: str
    path: RelativePath
