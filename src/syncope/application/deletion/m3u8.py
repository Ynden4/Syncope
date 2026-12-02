"""Byte-preserving removal of track references from M3U8 files.

The function never re-renders the whole playlist. It removes only exact
physical path references (their platform-aware ``path_key``) together with the
``#EXTINF`` line associated with them, and keeps every other byte untouched.
"""

from __future__ import annotations

import contextlib
from typing import Literal

from syncope.domain.devices.models import Device
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.playlists.errors import (
    InvalidM3U8Error,
    InvalidPlaylistEncodingError,
    InvalidPlaylistPathError,
)
from syncope.domain.playlists.paths import resolve_playlist_entry, validate_playlist_location
from syncope.domain.playlists.render import (
    MAX_RENDER_BYTES,
    MAX_RENDER_ENTRIES,
    parse_renderable_m3u8,
)
from syncope.exceptions import DomainError

_BOM = b"\xef\xbb\xbf"
_HEADER = b"#EXTM3U\n"

PurgeMode = Literal["block", "preserve"]


def _decode(data: bytes) -> tuple[bool, str]:
    if not isinstance(data, bytes):
        raise InvalidM3U8Error("playlist content must be bytes")
    if len(data) > MAX_RENDER_BYTES:
        raise InvalidM3U8Error(f"playlist exceeds the {MAX_RENDER_BYTES}-byte limit")
    has_bom = data.startswith(_BOM)
    payload = data[len(_BOM) :] if has_bom else data
    try:
        return has_bom, payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidPlaylistEncodingError("playlist file is not valid UTF-8") from exc


def _line_text(raw: str) -> str:
    return raw[:-1] if raw.endswith("\r") else raw


def _path_key(device: Device, playlist: DeviceLocation, line: str) -> str:
    location = resolve_playlist_entry(line, device=device, playlist_location=playlist)
    return location_keys(location).path_key


def _extinf_index(lines: list[str], path_index: int) -> int | None:
    index = path_index - 1
    while index >= 0 and not lines[index].strip():
        index -= 1
    if index >= 0 and lines[index].lstrip(" \t").startswith("#EXTINF:"):
        return index
    return None


def _render(lines: list[str], has_bom: bool) -> bytes:
    payload = "\n".join(lines).encode("utf-8")
    return (_BOM + payload) if has_bom else payload


def purge_m3u8(
    data: bytes,
    *,
    device: Device,
    playlist: DeviceLocation,
    targets: frozenset[str],
    unsupported: PurgeMode,
) -> tuple[bytes | None, tuple[int, ...]]:
    """Remove exact path references from one M3U8 copy.

    ``targets`` contains physical ``path_key`` values. In ``block`` mode the
    whole file must be a renderable track list and every path line must resolve;
    any HLS marker, invalid metadata or external reference is an error. In
    ``preserve`` mode only exact resolvable matches are removed and every other
    line is kept byte-for-byte.
    """
    if not isinstance(device, Device) or not isinstance(playlist, DeviceLocation):
        raise InvalidPlaylistPathError("a device and its playlist location are required")
    if playlist.device_id != device.device_id:
        raise InvalidPlaylistPathError("playlist location belongs to another device")
    if not playlist.raw_path.lower().endswith(".m3u8"):
        raise InvalidPlaylistPathError("only .m3u8 playlists can be purged")
    validate_playlist_location(device, playlist)
    if not isinstance(targets, (frozenset, set)) or any(not isinstance(item, str) or not item for item in targets):
        raise InvalidM3U8Error("targets must be a frozenset of non-empty path keys")

    normalized_targets = set(targets)
    for item in targets:
        with contextlib.suppress(DomainError):
            normalized_targets.add(location_keys(DeviceLocation(device.device_id, item)).path_key)
    targets = frozenset(normalized_targets)
    has_bom, text = _decode(data)
    lines = text.split("\n")

    if unsupported == "block":
        entries = parse_renderable_m3u8(
            (b"\xef\xbb\xbf" if has_bom else b"") + text.encode("utf-8"),
            max_entries=MAX_RENDER_ENTRIES,
        )
        removed_indices: set[int] = set()
        removed_lines: list[int] = []
        for entry in entries:
            key = _path_key(device, playlist, entry.location)
            if key not in targets:
                continue
            index = entry.line_number - 1
            removed_indices.add(index)
            extinf = _extinf_index(lines, index)
            if extinf is not None:
                removed_indices.add(extinf)
            removed_lines.append(entry.line_number)
        if not removed_indices:
            return None, ()
        kept = [line for index, line in enumerate(lines) if index not in removed_indices]
        output = _render(kept, has_bom) if kept and any(line for line in kept) else _HEADER
        return output, tuple(removed_lines)

    if unsupported != "preserve":
        raise InvalidM3U8Error("unsupported mode must be 'block' or 'preserve'")

    preserved_indices: set[int] = set()
    preserved_lines: list[int] = []
    for index, raw_line in enumerate(lines):
        line = _line_text(raw_line)
        stripped = line.lstrip(" \t")
        if not stripped or stripped.startswith("#"):
            continue
        try:
            key = _path_key(device, playlist, line)
        except DomainError:
            continue
        if key not in targets:
            continue
        preserved_indices.add(index)
        extinf = _extinf_index([_line_text(item) for item in lines], index)
        if extinf is not None and extinf not in preserved_indices:
            preserved_indices.add(extinf)
        preserved_lines.append(index + 1)
    if not preserved_indices:
        return None, ()
    kept = [line for index, line in enumerate(lines) if index not in preserved_indices]
    output = _render(kept, has_bom) if kept and any(line for line in kept) else _HEADER
    return output, tuple(preserved_lines)


def contains_unresolvable_lines(data: bytes, *, device: Device, playlist: DeviceLocation) -> bool:
    """Whether preserve mode had to keep a line that block mode would reject."""
    try:
        has_bom, text = _decode(data)
        parse_renderable_m3u8(
            (b"\xef\xbb\xbf" if has_bom else b"") + text.encode("utf-8"),
            max_entries=MAX_RENDER_ENTRIES,
        )
        for raw_line in text.split("\n"):
            line = _line_text(raw_line)
            stripped = line.lstrip(" \t")
            if not stripped or stripped.startswith("#"):
                continue
            resolve_playlist_entry(line, device=device, playlist_location=playlist)
    except DomainError:
        return True
    return False


__all__ = ["contains_unresolvable_lines", "purge_m3u8"]
