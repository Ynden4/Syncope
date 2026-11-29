"""Public facade for storage devices: descriptors, scan contracts and the transport port.

Descriptors are imported eagerly. `BaseDevice` and the scan contracts are
resolved lazily because `devices.ports`/`devices.scan` participate in the
`paths ↔ devices ↔ snapshots` import cycle (ADR-0008, ADR-0020).

Domain errors are intentionally not re-exported; import them from
`syncope.domain.devices.errors`.
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

from syncope.domain.devices.models import (
    Device,
    DeviceId,
    DeviceKind,
    DeviceRoot,
    RootRole,
    device_path,
    is_excluded_path,
    non_track_roots,
    normalize_android_storage,
    normalized_device_path,
    owning_root,
    path_key,
    playlist_roots,
    roles_for_path,
    track_roots,
)

if TYPE_CHECKING:
    from syncope.domain.devices.ports import BaseDevice
    from syncope.domain.devices.scan import (
        FilePrecondition,
        ScanIssue,
        ScanIssueKind,
        ScanPhase,
        ScanProgress,
        ScanProgressCallback,
        ScanResult,
    )

_LAZY: dict[str, str] = {
    "BaseDevice": "syncope.domain.devices.ports",
    "FilePrecondition": "syncope.domain.devices.scan",
    "ScanIssue": "syncope.domain.devices.scan",
    "ScanIssueKind": "syncope.domain.devices.scan",
    "ScanPhase": "syncope.domain.devices.scan",
    "ScanProgress": "syncope.domain.devices.scan",
    "ScanProgressCallback": "syncope.domain.devices.scan",
    "ScanResult": "syncope.domain.devices.scan",
}

__all__ = [
    "BaseDevice",
    "Device",
    "DeviceId",
    "DeviceKind",
    "DeviceRoot",
    "FilePrecondition",
    "RootRole",
    "ScanIssue",
    "ScanIssueKind",
    "ScanPhase",
    "ScanProgress",
    "ScanProgressCallback",
    "ScanResult",
    "device_path",
    "is_excluded_path",
    "non_track_roots",
    "normalize_android_storage",
    "normalized_device_path",
    "owning_root",
    "path_key",
    "playlist_roots",
    "roles_for_path",
    "track_roots",
]


def __getattr__(name: str) -> Any:
    module_name = _LAZY.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value
