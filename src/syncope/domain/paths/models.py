"""Domain value objects for device and library paths (ADR-0007)."""

from dataclasses import dataclass
from pathlib import PurePath, PurePosixPath, PureWindowsPath

from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.errors import InvalidPathError


@dataclass(frozen=True, slots=True)
class DeviceLocation:
    """Raw location of a file on a concrete device."""

    device_id: DeviceId
    raw_path: str

    def __post_init__(self) -> None:
        if not self.raw_path or any(ord(char) < 32 for char in self.raw_path):
            raise InvalidPathError("device location must not be empty or contain control characters")
        posix, windows = PurePosixPath(self.raw_path), PureWindowsPath(self.raw_path)
        if not (posix.is_absolute() or windows.is_absolute()) or ".." in posix.parts or ".." in windows.parts:
            raise InvalidPathError("device location must be absolute and contain no parent traversal")


@dataclass(slots=True, frozen=True)
class RelativePath:
    """Path within a library slot, independent of a device's file layout."""

    value: PurePath

    def __post_init__(self) -> None:
        path = self.value
        if path.anchor or ".." in path.parts:
            raise InvalidPathError("library path must be relative and must not contain parent traversal")
        # Backslashes in POSIX names would become separators on Windows.
        if any("\\" in part or PureWindowsPath(part).drive for part in path.parts):
            raise InvalidPathError("library path contains an ambiguous separator or drive")
        if any(ord(char) < 32 for char in str(path)):
            raise InvalidPathError("library path contains control characters")
        object.__setattr__(self, "value", PurePosixPath(*path.parts))


@dataclass(frozen=True, slots=True)
class CanonicalPath:
    """Canonical identity of a file in the library: a slot plus the path within it.

    Roots sharing a slot mirror the same section (ADR-0007). Different slots
    are deliberately distinct identities even when relative paths coincide.
    """

    slot: str
    path: RelativePath

    def __post_init__(self) -> None:
        if not self.slot.strip():
            raise InvalidPathError("canonical slot must not be empty")


WINDOWS = "windows"
POSIX = "posix"


@dataclass(frozen=True, slots=True)
class LocationKeys:
    """All lexical spellings persisted for one physical location."""

    platform: str
    path_key: str
    path_key_raw: str
    path_key_folded: str


def platform_for(raw_path: str) -> str:
    """Classify a raw path: a Windows drive/UNC anchor means Windows, otherwise POSIX."""
    return WINDOWS if PureWindowsPath(raw_path).drive else POSIX


def _with_forward_slashes(path: PurePath, platform: str) -> str:
    text = str(path)
    if platform == WINDOWS:
        text = text.replace("\\", "/")
    if text == "/" or (len(text) == 3 and text[1] == ":" and text.endswith("/")):
        return text
    return text.rstrip("/")


def location_keys_from_raw(raw_path: str) -> LocationKeys:
    """Build normalized keys from a raw path, preserving the original spelling.

    Windows keys are case-folded and use forward slashes; POSIX keys keep case.
    The same lexical rules are used by persistence and catalog reconciliation.
    """
    platform = platform_for(raw_path)
    path = PureWindowsPath(raw_path) if platform == WINDOWS else PurePosixPath(raw_path)
    path_key_raw = _with_forward_slashes(path, platform)
    path_key_folded = path_key_raw.casefold()
    path_key = path_key_folded if platform == WINDOWS else path_key_raw
    return LocationKeys(
        platform=platform,
        path_key=path_key,
        path_key_raw=path_key_raw,
        path_key_folded=path_key_folded,
    )


def location_keys(location: DeviceLocation) -> LocationKeys:
    """Build normalized keys for a validated device location."""
    return location_keys_from_raw(location.raw_path)
