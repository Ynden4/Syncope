"""Pure normalization between device layouts and the canonical library path (ADR-0007).

Roots may be nested. Longest-root resolution applies on the way in, and the
outgoing join refuses to produce a location that a deeper root would own under a
different slot or relative path: silently dropping such a mirror would report a
false complete coverage. Ordinary non-overlapping mirrors are preserved.
"""

from pathlib import PurePath, PureWindowsPath

from syncope.domain.devices.models import Device, DeviceKind, DeviceRoot, device_path
from syncope.domain.paths.errors import InvalidPathError
from syncope.domain.paths.models import CanonicalPath, DeviceLocation, RelativePath


def _pure(kind: DeviceKind, raw: str) -> PurePath:
    """Build a path of the flavour matching the device kind (Windows paths are case-insensitive)."""
    return device_path(kind, raw)


def _matching_root(device: Device, raw: PurePath) -> DeviceRoot | None:
    """Return the longest configured root owning a raw path."""
    best: DeviceRoot | None = None
    best_length = -1
    for root in device.roots:
        root_path = _pure(device.kind, root.raw)
        if not raw.is_relative_to(root_path):
            continue
        if len(root_path.parts) > best_length:
            best = root
            best_length = len(root_path.parts)
    return best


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
    owner = _matching_root(device, raw)
    if owner != root:
        owner_raw = owner.raw if owner is not None else "<none>"
        raise InvalidPathError(f"joined path is owned by nested root {owner_raw!r} instead of {root.raw!r}: {raw}")
    return DeviceLocation(device_id=device.device_id, raw_path=str(raw))


def to_canonical(location: DeviceLocation, device: Device) -> CanonicalPath | None:
    """Resolve a device location to its canonical (slot, path) via the longest matching root.

    Returns `None` when the location belongs to another device or lies outside all roots.
    """
    if location.device_id != device.device_id:
        return None
    raw = _pure(device.kind, location.raw_path)
    best_root = _matching_root(device, raw)
    if best_root is None:
        return None
    root_path = _pure(device.kind, best_root.raw)
    relative = raw.relative_to(root_path)
    return CanonicalPath(slot=best_root.slot, path=RelativePath(relative))


def to_locations(canonical: CanonicalPath, device: Device) -> tuple[DeviceLocation, ...]:
    """All device locations of a canonical path: one slot may have several roots on a device.

    Raises `InvalidPathError` when a mirror would be owned by a nested root and
    therefore could not round-trip back to the same canonical identity.
    """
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
