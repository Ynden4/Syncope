"""Playlist scan task DTOs."""

from __future__ import annotations

import math
from dataclasses import dataclass

from syncope.application.dto.tasks.base import (
    MAX_DIAGNOSTICS,
    MAX_ERROR_MESSAGE_LENGTH,
    MAX_MESSAGE_LENGTH,
    bounded_text,
)
from syncope.application.errors import InvalidTaskDataError
from syncope.domain.devices.models import DeviceId, DeviceKind


@dataclass(frozen=True, slots=True)
class PlaylistTaskContext:
    """Effective playlist scan request; no secrets and no device serials."""

    device_id: DeviceId
    device_name: str
    device_kind: DeviceKind
    roots: tuple[tuple[str, str], ...]
    excluded: tuple[tuple[str, str], ...]
    extensions: tuple[str, ...]
    max_file_bytes: int
    max_entries: int
    fingerprint: str
    scope: str = "playlists"

    def __post_init__(self) -> None:
        object.__setattr__(self, "roots", tuple(self.roots))
        object.__setattr__(self, "excluded", tuple(self.excluded))
        object.__setattr__(self, "extensions", tuple(self.extensions))
        if not self.extensions:
            raise InvalidTaskDataError("playlist context requires at least one extension")
        for name, value in (("max_file_bytes", self.max_file_bytes), ("max_entries", self.max_entries)):
            if type(value) is not int or value <= 0:
                raise InvalidTaskDataError(f"{name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class PlaylistTaskProgress:
    """Monotonic playlist counters committed atomically with each file checkpoint."""

    scanned: int = 0
    candidates: int = 0
    processed: int = 0
    created: int = 0
    updated: int = 0
    skipped: int = 0
    entries_resolved: int = 0
    entries_skipped: int = 0
    path: str | None = None

    def __post_init__(self) -> None:
        counters = (
            self.scanned,
            self.candidates,
            self.processed,
            self.created,
            self.updated,
            self.skipped,
            self.entries_resolved,
            self.entries_skipped,
        )
        if any(type(value) is not int or value < 0 for value in counters):
            raise InvalidTaskDataError("playlist progress counters must be non-negative integers")
        if self.processed != self.created + self.updated + self.skipped:
            raise InvalidTaskDataError("processed must equal created + updated + skipped")
        if not self.processed <= self.candidates <= self.scanned:
            raise InvalidTaskDataError("counters must satisfy processed <= candidates <= scanned")

    def merged(self, other: PlaylistTaskProgress) -> PlaylistTaskProgress:
        """Keep the later committed checkpoint; counters are already monotonic."""
        return other if other.processed >= self.processed else self


@dataclass(frozen=True, slots=True)
class PlaylistTaskDiagnostic:
    """One bounded playlist diagnostic with an optional source line number."""

    code: str
    path: str
    message: str
    line: int | None = None

    def __post_init__(self) -> None:
        if not self.code:
            raise InvalidTaskDataError("playlist diagnostic code must not be empty")
        object.__setattr__(self, "path", bounded_text(self.path, MAX_ERROR_MESSAGE_LENGTH))
        object.__setattr__(self, "message", bounded_text(self.message, MAX_MESSAGE_LENGTH))
        if self.line is not None and (type(self.line) is not int or self.line < 1):
            raise InvalidTaskDataError("playlist diagnostic line must be a positive integer or None")


@dataclass(frozen=True, slots=True)
class PlaylistTaskSummary:
    """Final playlist counters; `complete` means no candidate or entry was skipped."""

    scanned: int
    candidates: int
    processed: int
    created: int
    updated: int
    skipped: int
    entries_resolved: int
    entries_skipped: int
    enumeration_complete: bool
    complete: bool
    duration_seconds: float
    diagnostics: tuple[PlaylistTaskDiagnostic, ...] = ()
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
            raise InvalidTaskDataError("playlist summary counters must be non-negative integers")
        if self.processed != self.created + self.updated + self.skipped:
            raise InvalidTaskDataError("processed must equal created + updated + skipped")
        if not self.processed <= self.candidates <= self.scanned:
            raise InvalidTaskDataError("counters must satisfy processed <= candidates <= scanned")
        if not isinstance(self.enumeration_complete, bool) or not isinstance(self.complete, bool):
            raise InvalidTaskDataError("playlist summary completeness must be a boolean")
        if self.dropped_diagnostics < 0 or self.duration_seconds < 0 or not math.isfinite(self.duration_seconds):
            raise InvalidTaskDataError("summary duration and dropped count must not be negative")
        if len(self.diagnostics) > MAX_DIAGNOSTICS:
            raise InvalidTaskDataError("too many stored diagnostics")


__all__ = [
    "PlaylistTaskContext",
    "PlaylistTaskDiagnostic",
    "PlaylistTaskProgress",
    "PlaylistTaskSummary",
]
