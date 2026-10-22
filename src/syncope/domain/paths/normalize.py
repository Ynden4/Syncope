"""Pure normalization between device layouts and the canonical library path (ADR-0007).

Open design point (intentionally not handled yet): identical relative paths in
different slots, and a file mirrored under several roots of one slot, are not
resolved to a single identity here.
"""

from pathlib import PurePath, PureWindowsPath

from syncope.domain.devices.models import Device, DeviceKind, DeviceRoot, device_path
from syncope.domain.paths.errors import InvalidPathError
from syncope.domain.paths.models import CanonicalPath, DeviceLocation, RelativePath


def _pure(kind: DeviceKind, raw: str) -> PurePath:
    """Build a path of the flavour matching the device kind (Windows paths are case-insensitive)."""
    return device_path(kind, raw)


def _join(canonical: CanonicalPath, device: Device, root: DeviceRoot) -> DeviceLocation:
    if device.kind is DeviceKind.WINDOWS:
        for part in canonical.path.value.parts:
            if (
                any(char in '<>:"|?*' for char in part)
                or part.endswith((".", " "))
                or PureWindowsPath(part).is_reserved()
            ):
                raise InvalidPathError(f"name cannot be represented safely on Windows: {part!r}")
    root_path = _pure(device.kind, root.raw)
    raw = root_path.joinpath(*canonical.path.value.parts)
    if not raw.is_relative_to(root_path):
        raise InvalidPathError("destination escapes its library root")
    return DeviceLocation(device_id=device.device_id, raw_path=str(raw))


def to_canonical(location: DeviceLocation, device: Device) -> CanonicalPath | None:
    """Resolve a device location to its canonical (slot, path) via the longest matching root.

    Returns `None` when the location belongs to another device or lies outside all roots.
    """
    if location.device_id != device.device_id:
        return None
    raw = _pure(device.kind, location.raw_path)
    best_root: DeviceRoot | None = None
    best_rel: PurePath | None = None
    best_len = -1
    for root in device.roots:
        root_path = _pure(device.kind, root.raw)
        try:
            rel = raw.relative_to(root_path)
        except ValueError:
            continue
        root_len = len(root_path.parts)
        if root_len > best_len:
            best_root, best_rel, best_len = root, rel, root_len
    if best_root is None or best_rel is None:
        return None
    return CanonicalPath(slot=best_root.slot, path=RelativePath(best_rel))


def to_locations(canonical: CanonicalPath, device: Device) -> tuple[DeviceLocation, ...]:
    """All device locations of a canonical path: one slot may have several roots on a device."""
    locations: list[DeviceLocation] = []
    for root in device.roots:
        if root.slot != canonical.slot:
            continue
        locations.append(_join(canonical, device, root))
    return tuple(locations)


def to_target(canonical: CanonicalPath, device: Device) -> DeviceLocation | None:
    """Location under the device's main (target) root; `None` when the slots differ."""
    root = device.target_root
    if root.slot != canonical.slot:
        return None
    return _join(canonical, device, root)
