"""Strict M3U8 track-list parsing (playlist ingestion slice).

The parser is pure: it receives already verified bytes and returns ordered
temporary entries or one typed whole-file error. It never touches a device, a
database or the `Playlist` entity. Only the leading BOM is removed; invalid
UTF-8 is rejected instead of being replaced, and lines are split on LF only so
that a control character inside a path cannot silently create a new line.
"""

from __future__ import annotations

from dataclasses import dataclass

from syncope.domain.playlists.errors import (
    InvalidM3U8Error,
    InvalidPlaylistEncodingError,
    InvalidPlaylistPathError,
    TooManyPlaylistEntriesError,
    UnsupportedHlsPlaylistError,
)

_BOM = b"\xef\xbb\xbf"
_HLS_PREFIX = "#EXT-X-"


@dataclass(frozen=True, slots=True)
class M3U8Entry:
    """One non-comment path line with its original 1-based line number."""

    line_number: int
    text: str


def _decode(data: bytes) -> str:
    payload = data[len(_BOM) :] if data.startswith(_BOM) else data
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidPlaylistEncodingError("playlist file is not valid UTF-8") from exc


def parse_m3u8(data: bytes, *, max_entries: int) -> tuple[M3U8Entry, ...]:
    """Parse a UTF-8 M3U8 track list without resolving any path.

    Blank lines and comments (a first non-whitespace `#`) are ignored. Any
    `#EXT-X-*` directive rejects the whole file as HLS. A file with no path
    lines is a valid empty playlist. The entry limit is checked before a
    truncated result could be produced.
    """
    if not isinstance(data, bytes):
        raise InvalidM3U8Error("playlist content must be bytes")
    if type(max_entries) is not int or max_entries <= 0:
        raise InvalidM3U8Error("playlist entry limit must be a positive integer")
    text = _decode(data)
    entries: list[M3U8Entry] = []
    for line_number, raw_line in enumerate(text.split("\n"), start=1):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        stripped = line.lstrip(" \t")
        if not stripped:
            continue
        if stripped.startswith("#"):
            if stripped.startswith(_HLS_PREFIX):
                raise UnsupportedHlsPlaylistError(
                    f"HLS directive at line {line_number} is not a supported track list"
                )
            continue
        if any(ord(char) < 32 for char in line):
            raise InvalidPlaylistPathError(f"control character in playlist path at line {line_number}")
        entries.append(M3U8Entry(line_number=line_number, text=line))
        if len(entries) > max_entries:
            raise TooManyPlaylistEntriesError(f"playlist has more than {max_entries} entries")
    return tuple(entries)


__all__ = ["M3U8Entry", "parse_m3u8"]
