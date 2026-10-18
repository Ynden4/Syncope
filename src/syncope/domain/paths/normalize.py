"""Pure normalization between device layouts and the canonical library path (ADR-0007).

Open design point (intentionally not handled yet): identical relative paths in
different slots, and a file mirrored under several roots of one slot, are not
resolved to a single identity here.
"""

from pathlib import PurePath, PurePosixPath, PureWindowsPath

from syncope.domain.devices.models import Device, DeviceKind, DeviceRoot
from syncope.domain.paths.models import CanonicalPath, DeviceLocation, RelativePath


def _pure(kind: DeviceKind, raw: str) -> PurePath:
    """Build a path of the flavour matching the device kind (Windows paths are case-insensitive)."""
    return PureWindowsPath(raw) if kind is DeviceKind.WINDOWS else PurePosixPath(raw)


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
        raw = _pure(device.kind, root.raw).joinpath(*canonical.path.value.parts)
        locations.append(DeviceLocation(device_id=device.device_id, raw_path=str(raw)))
    return tuple(locations)


def to_target(canonical: CanonicalPath, device: Device) -> DeviceLocation | None:
    """Location under the device's main (target) root; `None` when the slots differ."""
    root = device.target_root
    if root.slot != canonical.slot:
        return None
    raw = _pure(device.kind, root.raw).joinpath(*canonical.path.value.parts)
    return DeviceLocation(device_id=device.device_id, raw_path=str(raw))
