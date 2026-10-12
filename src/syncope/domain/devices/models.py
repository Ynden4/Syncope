from dataclasses import dataclass
from enum import StrEnum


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
            raise ValueError("device id must not be empty")


@dataclass(frozen=True, slots=True)
class Device:
    """Descriptor of a storage node: identity and kind, no I/O."""

    device_id: DeviceId
    kind: DeviceKind
    name: str | None = None
