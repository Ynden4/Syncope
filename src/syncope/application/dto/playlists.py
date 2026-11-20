"""Playlist application DTOs: policy, scan outcome and read models.

The first slice uses fixed discovery limits; they are not configuration keys.
The application layer never imports SQLAlchemy, YAML or concrete transports.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass

from syncope.application.errors import InvalidCursorError
from syncope.domain.devices.models import DeviceId
from syncope.domain.playlists.models import PlaylistDiagnosticKind, PlaylistFormat, PlaylistId
from syncope.domain.tracks.models import TrackId
from syncope.exceptions import DomainError

DEFAULT_PLAYLIST_LIMIT = 50
MAX_PLAYLIST_LIMIT = 500
DEFAULT_PLAYLIST_MAX_FILE_BYTES = 4 * 1024 * 1024
DEFAULT_PLAYLIST_MAX_ENTRIES = 50_000


@dataclass(frozen=True, slots=True)
class PlaylistScanPolicy:
    """Frozen effective policy of one playlist discovery run."""

    extensions: frozenset[str]
    max_file_bytes: int = DEFAULT_PLAYLIST_MAX_FILE_BYTES
    max_entries: int = DEFAULT_PLAYLIST_MAX_ENTRIES

    def __post_init__(self) -> None:
        normalized = frozenset(
            item.strip().lower().lstrip(".") if isinstance(item, str) else "" for item in self.extensions
        )
        if not normalized or "" in normalized:
            raise ValueError("playlist policy requires non-empty extensions")
        object.__setattr__(self, "extensions", normalized)
        for name, value in (("max_file_bytes", self.max_file_bytes), ("max_entries", self.max_entries)):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class PlaylistScanOutcome:
    """Counters and bounded diagnostics returned to the task manager."""

    scanned: int
    candidates: int
    processed: int
    created: int
    updated: int
    skipped: int
    entries_resolved: int
    entries_skipped: int
    enumeration_complete: bool
    diagnostics: tuple[PlaylistDiagnostic, ...] = ()
    dropped_diagnostics: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        counters = (
            self.scanned,
            self.candidates,
            self.processed,
            self.created,
            self.updated,
            self.skipped,
            self.entries_resolved,
            self.entries_skipped,
            self.dropped_diagnostics,
        )
        if any(type(value) is not int or value < 0 for value in counters):
            raise ValueError("playlist outcome counters must be non-negative integers")
        if self.processed != self.created + self.updated + self.skipped:
            raise ValueError("processed must equal created + updated + skipped")
        if not self.processed <= self.candidates <= self.scanned:
            raise ValueError("counters must satisfy processed <= candidates <= scanned")
        if not isinstance(self.enumeration_complete, bool):
            raise ValueError("playlist outcome completeness must be a boolean")

    @property
    def complete(self) -> bool:
        """Enumeration and every candidate finished without skips."""
        return self.enumeration_complete and self.skipped == 0 and self.entries_skipped == 0


@dataclass(frozen=True, slots=True)
class PlaylistDiagnostic:
    """One bounded per-file or per-line diagnostic."""

    code: PlaylistDiagnosticKind
    path: str
    message: str
    line: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.code, PlaylistDiagnosticKind):
            raise ValueError("playlist diagnostic code must be a PlaylistDiagnosticKind")
        if not isinstance(self.path, str) or not self.path:
            raise ValueError("playlist diagnostic path must be a non-empty string")
        if not isinstance(self.message, str) or not self.message.strip():
            raise ValueError("playlist diagnostic message must be a non-empty string")
        if self.line is not None and (type(self.line) is not int or self.line < 1):
            raise ValueError("playlist diagnostic line must be a positive integer or None")


@dataclass(frozen=True, slots=True)
class PlaylistCursor:
    """Keyset position in the playlist list ordered by stable PlaylistId ASC."""

    playlist_id: PlaylistId

    def encode(self) -> str:
        """Opaque URL-safe cursor text."""
        raw = json.dumps([self.playlist_id.value]).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii")

    @classmethod
    def decode(cls, text: str) -> PlaylistCursor:
        """Parse cursor text produced by `encode`."""
        try:
            values = json.loads(base64.urlsafe_b64decode(text.encode("ascii")))
            if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], str):
                raise ValueError("cursor shape is invalid")
            if not values[0].strip():
                raise ValueError("cursor playlist id is empty")
            return cls(playlist_id=PlaylistId(values[0]))
        except (ValueError, TypeError, binascii.Error, DomainError) as exc:
            raise InvalidCursorError("invalid playlist cursor") from exc


@dataclass(frozen=True, slots=True)
class PlaylistHeader:
    """List/show representation of one physical playlist copy."""

    playlist_id: PlaylistId
    device_id: DeviceId
    name: str
    filename: str
    format: PlaylistFormat
    raw_path: str
    relative_path: str
    track_count: int

    def __post_init__(self) -> None:
        if type(self.track_count) is not int or self.track_count < 0:
            raise ValueError("playlist track count must be a non-negative integer")


@dataclass(frozen=True, slots=True)
class PlaylistEntryView:
    """One saved entry position and its resolved track id."""

    position: int
    track_id: TrackId

    def __post_init__(self) -> None:
        if type(self.position) is not int or self.position < 0:
            raise ValueError("playlist entry position must be a non-negative integer")


@dataclass(frozen=True, slots=True)
class PlaylistDetails:
    """A playlist header plus ordered entries, without loading track metadata."""

    header: PlaylistHeader
    entries: tuple[PlaylistEntryView, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "entries", tuple(self.entries))


@dataclass(frozen=True, slots=True)
class PlaylistPage:
    """One page of playlist headers with an optional continuation cursor."""

    items: tuple[PlaylistHeader, ...]
    next_cursor: PlaylistCursor | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "items", tuple(self.items))
