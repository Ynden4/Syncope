"""Lexical resolution of M3U8 path lines to managed device locations.

Resolution never touches the filesystem: it classifies a line in the syntax of
the device kind, resolves relative entries from the playlist directory while
refusing to climb above the owning root, folds `.`/`..` lexically and checks the
result against the configured roots and exclusions. Matching later uses only the
physical `(device_id, path_key)` pair; mirrors are not a fallback.
"""

from __future__ import annotations

import re
from pathlib import PurePath, PurePosixPath, PureWindowsPath

from syncope.domain.devices.models import Device, DeviceKind
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.paths.normalize import to_canonical
from syncope.domain.playlists.errors import (
    InvalidPlaylistPathError,
    UnsupportedPlaylistReferenceError,
)
from syncope.exceptions import DomainError

_URI_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:")
_WINDOWS_FORBIDDEN = frozenset('<>:"|?*')
_WINDOWS_NAMESPACES = ("\\\\?\\", "\\\\.\\", "//?/", "//./")
_ANDROID_EMULATED = re.compile(r"^/storage/emulated/\d+(?=/|$)")
_ANDROID_STORAGE_ALIASES = (
    "/sdcard",
    "/storage/self/primary",
    "/mnt/sdcard",
    "/storage/emulated/legacy",
)


def _pure(kind: DeviceKind, raw: str) -> PurePath:
    return PureWindowsPath(raw) if kind is DeviceKind.WINDOWS else PurePosixPath(raw)


def _classify_windows(raw: str) -> PurePath | None:
    if raw.startswith(_WINDOWS_NAMESPACES):
        raise InvalidPlaylistPathError("Windows device namespaces are not supported")
    if raw.startswith(("\\\\", "//")):
        raise UnsupportedPlaylistReferenceError("UNC and network references are not supported")
    if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
        if len(raw) == 2 or raw[2] not in "\\/":
            raise InvalidPlaylistPathError("drive-relative Windows paths are not supported")
        return PureWindowsPath(raw)
    if raw[0] in "\\/":
        raise InvalidPlaylistPathError("root-relative Windows paths are not supported")
    if _URI_SCHEME.match(raw):
        raise UnsupportedPlaylistReferenceError("URI references are not supported")
    return None


def _android_storage_prefix(device: Device) -> str | None:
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


def _canonicalize_android_storage(raw: str, device: Device) -> str:
    """Rewrite standard Android storage aliases to the configured root spelling.

    `/sdcard`, `/storage/self/primary`, `/mnt/sdcard` and the legacy path all
    name the same primary storage as `/storage/emulated/<user>`. Playlists
    written by Android apps commonly use `/sdcard` while a catalog scan stores
    `/storage/emulated/0`; without this lexical rewrite every such entry would
    be rejected as outside the configured roots. An explicit path for another
    emulated user is never remapped.
    """
    canonical = _android_storage_prefix(device)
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


def _classify_posix(raw: str) -> PurePath | None:
    if raw.startswith("//"):
        raise UnsupportedPlaylistReferenceError("UNC and network references are not supported")
    if "\\" in raw:
        raise InvalidPlaylistPathError("a backslash is not a POSIX path separator")
    if raw.startswith("/"):
        return PurePosixPath(raw)
    if _URI_SCHEME.match(raw):
        raise UnsupportedPlaylistReferenceError("URI references are not supported")
    if PureWindowsPath(raw).drive:
        raise InvalidPlaylistPathError("a foreign absolute path cannot be resolved on Android")
    return None


def _classify(kind: DeviceKind, raw: str) -> PurePath | None:
    return _classify_windows(raw) if kind is DeviceKind.WINDOWS else _classify_posix(raw)


def _deepest_root(device: Device, path: PurePath) -> tuple[str, PurePath] | None:
    best: tuple[str, PurePath] | None = None
    best_parts = -1
    for root in device.roots:
        root_path = _pure(device.kind, root.raw)
        if path.is_relative_to(root_path) and len(root_path.parts) > best_parts:
            best = (root.slot, root_path)
            best_parts = len(root_path.parts)
    return best


def _validate_components(kind: DeviceKind, path: PurePath) -> None:
    if kind is not DeviceKind.WINDOWS:
        return
    for part in path.parts[1:]:
        if (
            any(char in _WINDOWS_FORBIDDEN for char in part)
            or part.endswith((".", " "))
            or PureWindowsPath(part).is_reserved()
        ):
            raise InvalidPlaylistPathError(f"name cannot be represented safely on Windows: {part!r}")


def _resolve_relative(kind: DeviceKind, raw: str, root: PurePath, playlist_dir: PurePath) -> PurePath:
    pure = _pure(kind, raw)
    stack = list(playlist_dir.relative_to(root).parts)
    for part in pure.parts:
        if part in ("", "."):
            continue
        if part == "..":
            if not stack:
                raise InvalidPlaylistPathError("a relative entry escapes its playlist root")
            stack.pop()
            continue
        stack.append(part)
    return root.joinpath(*stack)


def validate_playlist_location(device: Device, playlist_location: DeviceLocation) -> None:
    """Require the playlist to be an owned, managed, non-excluded file location."""
    if not isinstance(device, Device) or not isinstance(playlist_location, DeviceLocation):
        raise InvalidPlaylistPathError("a device and its playlist location are required")
    if playlist_location.device_id != device.device_id:
        raise InvalidPlaylistPathError("playlist location belongs to another device")
    raw = playlist_location.raw_path
    if device.kind is DeviceKind.ANDROID:
        raw = _canonicalize_android_storage(raw, device)
    playlist_path = _pure(device.kind, raw)
    if not playlist_path.is_absolute():
        raise InvalidPlaylistPathError("playlist location must be absolute")
    if _deepest_root(device, playlist_path) is None:
        raise InvalidPlaylistPathError("playlist location is outside configured roots")
    roots = tuple(_pure(device.kind, root.raw) for root in device.roots)
    if playlist_path in roots:
        raise InvalidPlaylistPathError("a root directory cannot be a playlist file")
    excluded = tuple(_pure(device.kind, root.raw) for root in device.excluded)
    if any(playlist_path.is_relative_to(item) for item in excluded):
        raise InvalidPlaylistPathError("playlist location is inside an excluded folder")


def resolve_playlist_entry(
    raw: str,
    *,
    device: Device,
    playlist_location: DeviceLocation,
) -> DeviceLocation:
    """Resolve one M3U8 path line to a managed location on the same device.

    Relative entries are resolved from the playlist directory and may not climb
    above the deepest configured root that owns the playlist. Absolute entries
    of another configured root are accepted directly, but any `..` component is
    rejected. The final path must belong to a configured root, must not be a
    root directory itself and must not be excluded.
    """
    if not isinstance(raw, str) or not raw:
        raise InvalidPlaylistPathError("playlist entry must not be empty")
    if any(ord(char) < 32 for char in raw):
        raise InvalidPlaylistPathError("playlist entry contains control characters")
    validate_playlist_location(device, playlist_location)
    if device.kind is DeviceKind.ANDROID:
        raw = _canonicalize_android_storage(raw, device)
    playlist_raw = playlist_location.raw_path
    if device.kind is DeviceKind.ANDROID:
        playlist_raw = _canonicalize_android_storage(playlist_raw, device)
    playlist_path = _pure(device.kind, playlist_raw)
    owner = _deepest_root(device, playlist_path)
    assert owner is not None
    absolute = _classify(device.kind, raw)
    if absolute is not None:
        if ".." in absolute.parts:
            raise InvalidPlaylistPathError("absolute playlist entries must not contain parent traversal")
        candidate = absolute
    else:
        candidate = _resolve_relative(device.kind, raw, owner[1], playlist_path.parent)
    _validate_components(device.kind, candidate)
    final_owner = _deepest_root(device, candidate)
    if final_owner is None:
        raise InvalidPlaylistPathError(
            "entry is outside configured roots; add its folder to directory_pairs and run catalog scan"
        )
    roots = tuple(_pure(device.kind, root.raw) for root in device.roots)
    if candidate in roots:
        raise InvalidPlaylistPathError("a root directory cannot be a playlist entry")
    excluded = tuple(_pure(device.kind, root.raw) for root in device.excluded)
    if any(candidate.is_relative_to(item) for item in excluded):
        raise InvalidPlaylistPathError("entry is inside an excluded folder")
    try:
        location = DeviceLocation(device_id=device.device_id, raw_path=str(candidate))
    except DomainError as exc:
        raise InvalidPlaylistPathError(str(exc)) from exc
    if to_canonical(location, device) is None:
        raise InvalidPlaylistPathError("entry cannot be represented as a canonical library path")
    return location


__all__ = ["resolve_playlist_entry", "validate_playlist_location"]
