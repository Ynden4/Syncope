"""DTOs of the device registry (ADR-0026)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot

if TYPE_CHECKING:
    from syncope.application.dto.tasks import TaskRecord


@dataclass(frozen=True, slots=True)
class AdbScanOptions:
    """Effective ADB gateway options frozen for one scan (no serial, no secrets)."""

    host: str
    port: int
    connect_timeout: float
    read_timeout: float
    write_timeout: float
    max_connections: int


@dataclass(frozen=True, slots=True)
class ScanOptions:
    """Effective scan options frozen from the configuration at submit time."""

    workers: int
    progress_interval: float
    adb: AdbScanOptions | None = None


@dataclass(frozen=True, slots=True)
class DeviceEntry:
    """A configured device as seen by the registry.

    `device` is the validated domain descriptor and is present only for an
    enabled device; a disabled device is shown but never executed.
    """

    device_id: DeviceId
    name: str
    kind: DeviceKind
    enabled: bool
    roots: tuple[DeviceRoot, ...]
    target_root: DeviceRoot | None
    excluded: tuple[DeviceRoot, ...]
    options: ScanOptions
    fingerprint: str
    serial: str | None = None
    device: Device | None = None
    config_error: str | None = None
    playlist_target_root: DeviceRoot | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "roots", tuple(self.roots))
        object.__setattr__(self, "excluded", tuple(self.excluded))


class DeviceAvailability(StrEnum):
    """Reachability is never inferred without an explicit probe (ADR-0026)."""

    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class DeviceCard:
    """Registry entry enriched with run capability and the last journal observation."""

    entry: DeviceEntry
    runnable: bool
    unavailable_reason: str | None
    last_scan: TaskRecord | None
    availability: DeviceAvailability = DeviceAvailability.UNKNOWN
