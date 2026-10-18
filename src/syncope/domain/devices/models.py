"""Domain models for storage nodes (ADR-0008)."""

from dataclasses import dataclass
from enum import StrEnum

from syncope.domain.devices.errors import (
    EmptyDeviceIdError,
    EmptyDeviceRootError,
    InvalidDeviceRootsError,
)


class DeviceKind(StrEnum):
    """Kind of a storage node."""

    WINDOWS = "windows"
    ANDROID = "android"


@dataclass(frozen=True, slots=True)
class DeviceId:
    """Stable identifier of a device within the system."""

    value: str

    def __post_init__(self) -> None:
        if not self.value:
            raise EmptyDeviceIdError("device id must not be empty")


@dataclass(frozen=True, slots=True)
class DeviceRoot:
    """Raw root folder on a device, belonging to a library slot.

    Roots sharing a slot mirror the same library section — on one device or
    across devices (e.g. `C:\\Music` in slot `music` may be mirrored under both
    `/storage/emulated/0/Music` and `/storage/emulated/0/Downloads`).
    """

    raw: str
    slot: str

    def __post_init__(self) -> None:
        if not self.raw:
            raise EmptyDeviceRootError("device root must not be empty")
        if not self.slot:
            raise EmptyDeviceRootError("device root slot must not be empty")


@dataclass(frozen=True, slots=True)
class Device:
    """Descriptor of a storage node: identity and folder layout, no I/O.

    `roots` — folders the catalog scans (each belongs to a slot); `target_root`
    — the designated main folder where synchronized tracks are copied (must be
    one of `roots`); `excluded` — folders skipped while scanning.
    """

    device_id: DeviceId
    kind: DeviceKind
    roots: tuple[DeviceRoot, ...]
    target_root: DeviceRoot
    excluded: tuple[DeviceRoot, ...] = ()
    name: str | None = None

    def __post_init__(self) -> None:
        if not self.roots:
            raise InvalidDeviceRootsError("device must have at least one root folder")
        if self.target_root not in self.roots:
            raise InvalidDeviceRootsError("target root must be one of the root folders")
        if self.target_root in self.excluded:
            raise InvalidDeviceRootsError("target root must not be excluded")
