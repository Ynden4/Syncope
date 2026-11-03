"""Android path validation, root alias mapping and containment checks."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import PurePosixPath

from syncope.domain.devices.errors import InvalidDeviceRootsError
from syncope.domain.devices.models import Device, DeviceKind, DeviceRoot, device_path, path_key
from syncope.domain.paths.errors import InvalidPathError
from syncope.domain.paths.models import CanonicalPath, DeviceLocation
from syncope.domain.paths.normalize import to_locations
from syncope.infra._namespace import contains_reserved_component
from syncope.infra.adb._client import AdbGateway, RemoteStat
from syncope.infra.adb._shell import (
    ChainEntry,
    directory_mode,
    ensure_directories,
    resolve_root,
    stat_chain,
    symlink_mode,
)
from syncope.infra.adb.errors import (
    AdbAccessError,
    AdbBoundaryError,
    AdbExcludedPathError,
    AdbNotADirectoryError,
    AdbNotFoundError,
    AdbRootMappingChangedError,
    AdbRootUnavailableError,
    AdbUnsafePathError,
)


def _pure(raw: str) -> PurePosixPath:
    """Validate an Android path and return its normalized POSIX form."""
    try:
        return PurePosixPath(device_path(DeviceKind.ANDROID, raw))
    except (InvalidDeviceRootsError, InvalidPathError) as error:
        raise AdbBoundaryError(str(error)) from error


def matching_root(device: Device, path: PurePosixPath) -> DeviceRoot | None:
    """Return the longest configured root containing the path."""
    best: DeviceRoot | None = None
    best_length = -1
    for root in device.roots:
        root_path = _pure(root.raw)
        if not path.is_relative_to(root_path):
            continue
        if len(root_path.parts) > best_length:
            best = root
            best_length = len(root_path.parts)
    return best


def is_excluded(device: Device, path: PurePosixPath) -> bool:
    """Whether a configured path lies inside an excluded subtree."""
    return any(path.is_relative_to(_pure(root.raw)) for root in device.excluded)


def validate_device_location(device: Device, location: DeviceLocation) -> PurePosixPath:
    """Validate device ownership and managed boundaries for a direct operation."""
    if location.device_id != device.device_id:
        raise AdbBoundaryError("location belongs to another device")
    path = _pure(location.raw_path)
    if contains_reserved_component(path):
        raise AdbBoundaryError(f"location uses a reserved service namespace: {location.raw_path}")
    root = matching_root(device, path)
    if root is None:
        raise AdbBoundaryError(f"location is outside managed roots: {location.raw_path}")
    if is_excluded(device, path):
        raise AdbExcludedPathError(f"location is excluded: {location.raw_path}")
    if path == _pure(root.raw):
        raise AdbBoundaryError("a file operation cannot target a managed root")
    return path


def canonical_paths(device: Device, canonical: CanonicalPath) -> tuple[PurePosixPath, ...]:
    """Expand a canonical path into every non-excluded configured mirror."""
    if not any(root.slot == canonical.slot for root in device.roots):
        raise AdbBoundaryError(f"unknown library slot: {canonical.slot}")
    try:
        locations = to_locations(canonical, device)
    except (InvalidPathError, InvalidDeviceRootsError) as error:
        raise AdbBoundaryError(str(error)) from error
    paths = tuple(_pure(location.raw_path) for location in locations)
    for path in paths:
        if contains_reserved_component(path):
            raise AdbBoundaryError(f"canonical path uses a reserved service namespace: {path}")
    allowed = tuple(path for path in paths if not is_excluded(device, path))
    if not allowed:
        raise AdbExcludedPathError(f"canonical path is entirely excluded: {canonical.slot}/{canonical.path.value}")
    return allowed


def all_scan_roots(device: Device) -> tuple[PurePosixPath, ...]:
    """Return all managed roots that are not excluded."""
    candidates = tuple(_pure(root.raw) for root in device.roots)
    for root in candidates:
        if contains_reserved_component(root):
            raise AdbBoundaryError(f"managed root uses a reserved service namespace: {root}")
    roots = tuple(root for root in candidates if not is_excluded(device, root))
    if not roots:
        raise AdbExcludedPathError("all device roots are excluded")
    return roots


def relevant_exclusions(device: Device, scope: tuple[PurePosixPath, ...]) -> tuple[str, ...]:
    """Return configured exclusions intersecting the observed scope."""
    result: list[str] = []
    for root in device.excluded:
        excluded = _pure(root.raw)
        if any(path.is_relative_to(excluded) or excluded.is_relative_to(path) for path in scope):
            result.append(root.raw)
    return tuple(result)


def path_sort_key(path: PurePosixPath) -> str:
    """Deterministic case-sensitive ordering key for Android paths."""
    return path_key(DeviceKind.ANDROID, str(path))


@dataclass(frozen=True, slots=True)
class RootMapping:
    """Configured root and the physical path it resolved to when opened."""

    root: DeviceRoot
    configured: PurePosixPath
    physical: PurePosixPath | None


class AndroidPathMap:
    """Per-adapter root alias map that detects physical mapping changes."""

    def __init__(self, device: Device) -> None:
        """Create a mapping cache bound to one device descriptor."""
        self._device = device
        self._lock = asyncio.Lock()
        self._mapping: dict[str, PurePosixPath | None] | None = None

    async def ensure(self, gateway: AdbGateway, *, require_all: bool = True) -> dict[str, PurePosixPath | None]:
        """Resolve configured roots and reject silent alias changes."""
        async with self._lock:
            resolved: dict[str, PurePosixPath | None] = {}
            for root in self._device.roots:
                configured_root = _pure(root.raw)
                if contains_reserved_component(configured_root):
                    raise AdbBoundaryError(f"managed root uses a reserved service namespace: {configured_root}")
                if is_excluded(self._device, configured_root):
                    continue
                physical = await resolve_root(gateway, root.raw)
                if physical is not None:
                    physical_path = PurePosixPath(physical)
                    if (
                        not physical_path.is_absolute()
                        or ".." in physical_path.parts
                        or any(ord(char) < 32 for char in physical)
                    ):
                        raise AdbUnsafePathError(f"root resolved to an unsafe physical path: {root.raw}")
                    resolved[root.raw] = physical_path
                else:
                    resolved[root.raw] = None
            if self._mapping is None:
                self._mapping = resolved
            else:
                for raw, resolved_physical in resolved.items():
                    if self._mapping.get(raw) != resolved_physical:
                        raise AdbRootMappingChangedError(f"configured root changed its physical mapping: {raw}")
            if require_all:
                missing = [raw for raw, physical in resolved.items() if physical is None]
                if missing:
                    raise AdbRootUnavailableError(f"device root is unavailable: {missing[0]}")
            return dict(self._mapping)

    def physical(self, path: PurePosixPath, mapping: dict[str, PurePosixPath | None]) -> PurePosixPath:
        """Translate a configured path into its mapped physical path."""
        root = matching_root(self._device, path)
        if root is None:
            raise AdbBoundaryError(f"path is outside managed roots: {path}")
        physical_root = mapping.get(root.raw)
        if physical_root is None:
            raise AdbRootUnavailableError(f"device root is unavailable: {root.raw}")
        relative = path.relative_to(_pure(root.raw))
        return physical_root.joinpath(*relative.parts)

    def physical_root(self, path: PurePosixPath, mapping: dict[str, PurePosixPath | None]) -> PurePosixPath:
        """Return the mapped physical root containing a configured path."""
        root = matching_root(self._device, path)
        if root is None:
            raise AdbBoundaryError(f"path is outside managed roots: {path}")
        physical_root = mapping.get(root.raw)
        if physical_root is None:
            raise AdbRootUnavailableError(f"device root is unavailable: {root.raw}")
        return physical_root

    def configured(self, physical: PurePosixPath, mapping: dict[str, PurePosixPath | None]) -> PurePosixPath | None:
        """Translate a physical path under a resolved root back to configured space."""
        best: PurePosixPath | None = None
        best_length = -1
        for root in self._device.roots:
            physical_root = mapping.get(root.raw)
            if physical_root is None or not physical.is_relative_to(physical_root):
                continue
            relative = physical.relative_to(physical_root)
            candidate = _pure(root.raw).joinpath(*relative.parts)
            if len(physical_root.parts) > best_length:
                best = candidate
                best_length = len(physical_root.parts)
        return best


async def ensure_parent_chain(
    gateway: AdbGateway,
    physical_root: PurePosixPath,
    physical_target: PurePosixPath,
    *,
    create: bool,
) -> tuple[ChainEntry, ...]:
    """Inspect every component from a managed root to a target parent.

    Symbols links are rejected at every component; missing intermediate
    directories are either an error or are created when ``create`` is true.
    """
    if not physical_target.is_relative_to(physical_root):
        raise AdbBoundaryError(f"target is outside its mapped root: {physical_target}")
    prefixes: list[PurePosixPath] = [physical_root]
    if physical_target == physical_root:
        relative_parent = PurePosixPath()
    else:
        relative_parent = physical_target.parent.relative_to(physical_root)
    current = physical_root
    for part in relative_parent.parts:
        current = current / part
        prefixes.append(current)
    entries = await stat_chain(gateway, [str(path) for path in prefixes])
    missing: list[str] = []
    for entry in entries:
        if entry.stat is None:
            if entry.path == str(physical_root):
                raise AdbRootUnavailableError(f"device root is unavailable: {physical_root}")
            missing.append(entry.path)
            continue
        if symlink_mode(entry.stat.mode):
            raise AdbUnsafePathError(f"symlink is not allowed in a managed path: {entry.path}")
        if not directory_mode(entry.stat.mode):
            raise AdbNotADirectoryError(f"not a directory: {entry.path}")
    if missing:
        if not create:
            raise AdbNotFoundError(f"parent directory does not exist: {missing[0]}")
        await ensure_directories(gateway, missing)
        rechecked = await stat_chain(gateway, missing)
        for entry in rechecked:
            if entry.stat is None:
                raise AdbAccessError(f"directory was not created: {entry.path}")
            if symlink_mode(entry.stat.mode):
                raise AdbUnsafePathError(f"symlink is not allowed in a managed path: {entry.path}")
            if not directory_mode(entry.stat.mode):
                raise AdbNotADirectoryError(f"not a directory: {entry.path}")
    return entries


async def verify_root(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    configured: PurePosixPath,
    physical_root: PurePosixPath,
) -> None:
    """Re-confirm a managed root mapping and that its physical object is a directory.

    Used after a negative leaf observation: a missing, replaced, symlinked or
    inaccessible root must never be reported as a successfully absent leaf.
    """
    mapping = await path_map.ensure(gateway, require_all=False)
    root = matching_root(device, configured)
    if root is None:
        raise AdbBoundaryError(f"path is outside managed roots: {configured}")
    mapped = mapping.get(root.raw)
    if mapped is None:
        raise AdbRootUnavailableError(f"device root is unavailable: {root.raw}")
    if mapped != physical_root:
        raise AdbRootMappingChangedError(f"configured root changed its physical mapping: {root.raw}")
    observed = await gateway.stat(str(physical_root))
    if observed is None:
        raise AdbRootUnavailableError(f"device root is unavailable: {root.raw}")
    if symlink_mode(observed.mode):
        raise AdbUnsafePathError(f"symlink is not allowed in a managed path: {physical_root}")
    if not directory_mode(observed.mode):
        raise AdbNotADirectoryError(f"not a directory: {physical_root}")


async def observe_leaf(gateway: AdbGateway, path: PurePosixPath) -> RemoteStat | None:
    """Observe a leaf after its parent chain has been checked."""
    return await gateway.stat(str(path))
