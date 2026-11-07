"""Platform-aware lexical keys for device locations (ADR-0004, ADR-0020).

Windows paths are case-insensitive and may be spelled with either separator;
POSIX paths are case-sensitive. Keys never touch the filesystem.
"""

from dataclasses import dataclass
from pathlib import PurePath, PurePosixPath, PureWindowsPath

from syncope.domain.paths.models import DeviceLocation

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
    """Classify a raw path: a Windows drive/UNC anchor means Windows, otherwise POSIX.

    The heuristic is lexical. A POSIX path starting with `//` is indistinguishable
    from a UNC share and is classified as Windows; this limitation is documented
    in ADR-0024.
    """
    return WINDOWS if PureWindowsPath(raw_path).drive else POSIX


def _with_forward_slashes(path: PurePath, platform: str) -> str:
    text = str(path)
    if platform == WINDOWS:
        text = text.replace("\\", "/")
    if text == "/" or (len(text) == 3 and text[1] == ":" and text.endswith("/")):
        return text
    return text.rstrip("/")


def location_keys_from_raw(raw_path: str) -> LocationKeys:
    """Build normalized keys from a raw path, preserving the original spelling."""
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
