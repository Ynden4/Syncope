"""Domain models for storage nodes (ADR-0008)."""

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

    def __post_init__(self) -> None:
        if not self.raw.strip():
            raise EmptyDeviceRootError("device root must not be empty")
        if not self.slot.strip():
            raise EmptyDeviceRootError("device root slot must not be empty")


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
    target_root: DeviceRoot
    excluded: tuple[DeviceRoot, ...] = ()
    name: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "roots", tuple(self.roots))
        object.__setattr__(self, "excluded", tuple(self.excluded))
        if not self.roots:
            raise InvalidDeviceRootsError("device must have at least one root folder")
        if self.target_root not in self.roots:
            raise InvalidDeviceRootsError("target root must be one of the root folders")
        paths = [device_path(self.kind, root.raw) for root in self.roots]
        if len(set(paths)) != len(paths):
            raise InvalidDeviceRootsError("equivalent roots must not be repeated, including across slots")
        target = device_path(self.kind, self.target_root.raw)
        for excluded in self.excluded:
            if target.is_relative_to(device_path(self.kind, excluded.raw)):
                raise InvalidDeviceRootsError("target root must not be covered by an excluded folder")
