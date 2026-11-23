"""Platform-aware lexical scope helpers shared by the service and the SQL read port."""

from __future__ import annotations

from collections.abc import Sequence

from syncope.domain.devices.models import DeviceKind, device_path


def scope_path_key(kind: DeviceKind, raw: str) -> str:
    """Normalize one absolute path exactly like `track_locations.path_key`."""
    path = device_path(kind, raw)
    text = str(path)
    if kind is DeviceKind.WINDOWS:
        return text.replace("\\", "/").casefold()
    return text


def scope_contains(
    kind: DeviceKind,
    raw_location: str,
    roots: Sequence[str],
    excluded: Sequence[str],
) -> bool:
    """Whether a physical location is strictly below a root and outside exclusions."""
    if not roots:
        return True
    location = device_path(kind, raw_location)
    root_paths = [device_path(kind, root) for root in roots]
    excluded_paths = [device_path(kind, item) for item in excluded]
    for root in root_paths:
        if location == root or not location.is_relative_to(root):
            continue
        return not any(location == item or location.is_relative_to(item) for item in excluded_paths)
    return False


__all__ = ["scope_contains", "scope_path_key"]
