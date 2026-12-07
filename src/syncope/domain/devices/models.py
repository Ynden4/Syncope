"""Domain models for storage nodes (ADR-0008)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePath, PurePosixPath, PureWindowsPath

from syncope.domain.devices.errors import (
    EmptyDeviceIdError,
    EmptyDeviceRootError,
    InvalidDeviceRootsError,
)


class DeviceKind(StrEnum):
    """Kind of a storage node."""

    WINDOWS = "windows"
    ANDROID = "android"


class RootRole(StrEnum):
    """Allowed content kind of one configured root."""

    TRACKS = "tracks"
    PLAYLISTS = "playlists"


_ANDROID_EMULATED = re.compile(r"^/storage/emulated/\d+(?=/|$)")
_ANDROID_STORAGE_ALIASES = (
    "/sdcard",
    "/storage/self/primary",
    "/mnt/sdcard",
    "/storage/emulated/legacy",
)


def device_path(kind: DeviceKind, raw: str) -> PurePath:
    """Parse an absolute lexical path, rejecting traversal and Windows namespaces.

    This does not resolve symlinks/junctions. I/O adapters must check resolved
    containment immediately before opening a file and must not follow links.
    """
    path = PureWindowsPath(raw) if kind is DeviceKind.WINDOWS else PurePosixPath(raw)
    if not path.is_absolute() or ".." in path.parts or any(ord(char) < 32 for char in raw):
        raise InvalidDeviceRootsError("device paths must be absolute and contain no traversal or control characters")
    if kind is DeviceKind.WINDOWS and str(path).startswith(("\\\\?\\", "\\\\.\\")):
        raise InvalidDeviceRootsError("Windows device namespaces are not supported")
    if kind is DeviceKind.WINDOWS:
        for part in path.parts[1:]:
            if (
                any(char in '<>:"|?*' for char in part)
                or part.endswith((".", " "))
                or PureWindowsPath(part).is_reserved()
            ):
                raise InvalidDeviceRootsError("Windows path contains an invalid or reserved component")
    return path


def path_key(kind: DeviceKind, raw: str) -> str:
    """Platform-aware lexical identity, independent of separator spelling."""
    path = device_path(kind, raw)
    return str(path).lower() if kind is DeviceKind.WINDOWS else str(path)


def android_path_forms(raw: str) -> frozenset[str]:
    """Equivalent primary-storage spellings of one Android path."""
    match = _ANDROID_EMULATED.match(raw)
    if match is not None:
        prefix = match.group(0)
        user = prefix.rsplit("/", 1)[-1]
        rest = raw[len(prefix) :]
        if user != "0":
            return frozenset({f"/storage/emulated/{user}{rest}"})
        return frozenset({f"/storage/emulated/0{rest}", *(f"{alias}{rest}" for alias in _ANDROID_STORAGE_ALIASES)})
    for alias in _ANDROID_STORAGE_ALIASES:
        if raw == alias or raw.startswith(alias + "/"):
            rest = raw[len(alias) :]
            return frozenset({f"/storage/emulated/0{rest}", *(f"{item}{rest}" for item in _ANDROID_STORAGE_ALIASES)})
    return frozenset({raw})


@dataclass(frozen=True, slots=True)
class DeviceId:
    """Stable identifier of a device within the system."""

    value: str

    def __post_init__(self) -> None:
        if not self.value.strip():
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
    roles: frozenset[RootRole] = frozenset(RootRole)

    def __post_init__(self) -> None:
        if not self.raw.strip():
            raise EmptyDeviceRootError("device root must not be empty")
        if not self.slot.strip():
            raise EmptyDeviceRootError("device root slot must not be empty")
        roles = frozenset(self.roles)
        if not roles:
            raise InvalidDeviceRootsError("device root must have at least one role")
        if any(not isinstance(role, RootRole) for role in roles):
            raise InvalidDeviceRootsError("device root roles must be RootRole values")
        object.__setattr__(self, "roles", roles)


def android_storage_prefix(device: Device) -> str | None:
    """Pick the storage form used by configured roots (emulated user or alias)."""
    for root in device.roots:
        match = _ANDROID_EMULATED.match(root.raw)
        if match is not None:
            return match.group(0)
    for root in device.roots:
        for alias in _ANDROID_STORAGE_ALIASES:
            if root.raw == alias or root.raw.startswith(alias + "/"):
                return alias
    return None


def normalize_android_storage(device: Device, raw: str) -> str:
    """Rewrite standard Android storage aliases to the configured root spelling.

    `/sdcard`, `/storage/self/primary`, `/mnt/sdcard` and the legacy path all
    name the same primary storage as `/storage/emulated/<user>`. An explicit
    path for another emulated user is never remapped.
    """
    canonical = android_storage_prefix(device)
    if canonical is None:
        return raw
    for alias in _ANDROID_STORAGE_ALIASES:
        if raw == alias or raw.startswith(alias + "/"):
            return canonical + raw[len(alias) :]
    match = _ANDROID_EMULATED.match(raw)
    if match is not None:
        if _ANDROID_EMULATED.match(canonical):
            return raw
        if match.group(0) != "/storage/emulated/0":
            return raw
        return canonical + raw[len(match.group(0)) :]
    return raw


def normalized_device_path(device: Device, raw: str) -> PurePath:
    """Normalize one raw path to the platform spelling used by configured roots."""
    if device.kind is DeviceKind.ANDROID:
        raw = normalize_android_storage(device, raw)
    return device_path(device.kind, raw)


def owning_root(device: Device, raw: str) -> DeviceRoot | None:
    """Return the deepest configured root containing one physical path."""
    path = normalized_device_path(device, raw)
    best: DeviceRoot | None = None
    best_parts = -1
    for root in device.roots:
        root_path = device_path(device.kind, root.raw)
        if not path.is_relative_to(root_path):
            continue
        if len(root_path.parts) > best_parts:
            best = root
            best_parts = len(root_path.parts)
    return best


def roles_for_path(device: Device, raw: str) -> frozenset[RootRole]:
    """Roles of the deepest configured root; a root path itself owns no files."""
    root = owning_root(device, raw)
    if root is None:
        return frozenset()
    if normalized_device_path(device, raw) == device_path(device.kind, root.raw):
        return frozenset()
    return root.roles


def is_excluded_path(device: Device, raw: str) -> bool:
    """Whether a physical path is covered by an explicit device exclusion."""
    path = normalized_device_path(device, raw)
    return any(path.is_relative_to(device_path(device.kind, root.raw)) for root in device.excluded)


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
    target_root: DeviceRoot | None = None
    excluded: tuple[DeviceRoot, ...] = ()
    playlist_target_root: DeviceRoot | None = None
    name: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "roots", tuple(self.roots))
        object.__setattr__(self, "excluded", tuple(self.excluded))
        if not self.roots:
            raise InvalidDeviceRootsError("device must have at least one root folder")
        track_roots = tuple(root for root in self.roots if RootRole.TRACKS in root.roles)
        if track_roots and self.target_root is None:
            raise InvalidDeviceRootsError("a device with track roots requires a target root")
        if self.target_root is not None:
            if self.target_root not in self.roots:
                raise InvalidDeviceRootsError("target root must be one of the root folders")
            if RootRole.TRACKS not in self.target_root.roles:
                raise InvalidDeviceRootsError("target root must have the tracks role")
        if self.playlist_target_root is not None:
            if self.playlist_target_root not in self.roots:
                raise InvalidDeviceRootsError("playlist target root must be one of the root folders")
            if RootRole.PLAYLISTS not in self.playlist_target_root.roles:
                raise InvalidDeviceRootsError("playlist target root must have the playlists role")
        paths = [device_path(self.kind, root.raw) for root in self.roots]
        if len(set(paths)) != len(paths):
            raise InvalidDeviceRootsError("equivalent roots must not be repeated, including across slots")
        targets = tuple(
            device_path(self.kind, root.raw)
            for root in (self.target_root, self.playlist_target_root)
            if root is not None
        )
        for excluded in self.excluded:
            excluded_path = device_path(self.kind, excluded.raw)
            if any(target.is_relative_to(excluded_path) for target in targets):
                raise InvalidDeviceRootsError("target root must not be covered by an excluded folder")


def track_roots(device: Device) -> tuple[DeviceRoot, ...]:
    """Configured roots whose files are tracks."""
    return tuple(root for root in device.roots if RootRole.TRACKS in root.roles)


def playlist_roots(device: Device) -> tuple[DeviceRoot, ...]:
    """Configured roots whose files are playlists."""
    return tuple(root for root in device.roots if RootRole.PLAYLISTS in root.roles)


def non_track_roots(device: Device) -> tuple[DeviceRoot, ...]:
    """Configured roots in which files are never tracks."""
    return tuple(root for root in device.roots if RootRole.TRACKS not in root.roles)
