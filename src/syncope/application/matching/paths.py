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
    denied: Sequence[str] = (),
) -> bool:
    """Whether a physical location is strictly below an allowed root.

    A nested denial without the tracks role excludes its subtree unless an
    allowed root deeper than that denial re-includes the path. Exclusions apply
    to the whole expression.
    """
    if not roots:
        return False
    location = device_path(kind, raw_location)
    root_paths = [device_path(kind, root) for root in roots]
    matching_roots = [root for root in root_paths if location != root and location.is_relative_to(root)]
    if not matching_roots:
        return False
    excluded_paths = [device_path(kind, item) for item in excluded]
    if any(location == item or location.is_relative_to(item) for item in excluded_paths):
        return False
    denied_paths = [device_path(kind, item) for item in denied]
    for denied_path in denied_paths:
        if location != denied_path and not location.is_relative_to(denied_path):
            continue
        if not any(
            len(root.parts) > len(denied_path.parts) and location.is_relative_to(root) for root in matching_roots
        ):
            return False
    return True


__all__ = ["scope_contains", "scope_path_key"]
