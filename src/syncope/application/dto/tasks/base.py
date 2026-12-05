"""Task journal base DTOs: identity, state machine, events and shared limits (ADR-0026).

All timestamps are timezone-aware UTC. Records are immutable; every state
change produces a new record with an incremented `version`, which the journal
uses for conditional updates.
"""

from __future__ import annotations

import base64
import binascii
import json
import math
import unicodedata
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from syncope.application.dto.devices import ScanOptions
from syncope.application.errors import (
    InvalidCursorError,
    InvalidTaskDataError,
    InvalidTaskTransitionError,
)
from syncope.domain.devices.models import DeviceId, DeviceKind

if TYPE_CHECKING:
    from syncope.application.dto.tasks.record import TaskRecord

PAYLOAD_VERSION = 1
"""Version of the serialized `device_scan` context/progress/summary/error payloads."""

CATALOG_PAYLOAD_VERSION = 2
"""Version of the serialized `catalog_scan` payloads; v1 decoders stay supported."""

PLAYLIST_PAYLOAD_VERSION = 1
"""Version of the serialized `playlist_scan` payloads."""

MATCHING_PAYLOAD_VERSION = 1
"""Version of the serialized `matching` payloads."""

SYNC_PAYLOAD_VERSION = 1
"""Version of dry/apply synchronization payloads."""

PLAYLIST_SYNC_PAYLOAD_VERSION = 1
"""Version of the playlist discovery/planning/apply payloads."""

FULL_SYNC_PAYLOAD_VERSION = 1
"""Version of the full-sync context/progress/summary payloads."""

MAX_DIAGNOSTICS = 100
MAX_MESSAGE_LENGTH = 300
MAX_ERROR_MESSAGE_LENGTH = 500
MAX_PAGE_SIZE = 500
MAX_CATALOG_BATCH = 100


_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}


def escape_control(text: str) -> str:
    """Replace control characters with visible escapes so output cannot spoof a terminal."""
    return "".join(
        _ESCAPES.get(char, f"\\x{ord(char):02x}" if ord(char) <= 255 else f"\\u{ord(char):04x}")
        if unicodedata.category(char) in ("Cc", "Cf")
        else char
        for char in text
    )


def bounded_text(text: str, limit: int) -> str:
    """Escape control characters and cut the text to `limit` characters."""
    cleaned = escape_control(text)
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(limit - 1, 0)] + "."


def ensure_utc(value: datetime, name: str) -> datetime:
    """Validate a timezone-aware timestamp and normalize it to UTC."""
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise InvalidTaskDataError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class TaskId:
    """Opaque identifier of one task."""

    value: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.value, str)
            or not self.value
            or len(self.value) > 64
            or any(char.isspace() or ord(char) < 32 for char in self.value)
        ):
            raise InvalidTaskDataError("task id must be a non-empty string without whitespace")

    def __str__(self) -> str:
        return self.value


class TaskKind(StrEnum):
    """Kind of work recorded in the journal."""

    DEVICE_SCAN = "device_scan"
    CATALOG_SCAN = "catalog_scan"
    PLAYLIST_SCAN = "playlist_scan"
    MATCHING = "matching"
    CATALOG_SYNC_PLAN = "catalog_sync_plan"
    CATALOG_SYNC_APPLY = "catalog_sync_apply"
    PLAYLIST_DISCOVER = "playlist_discover"
    PLAYLIST_SYNC_PLAN = "playlist_sync_plan"
    PLAYLIST_SYNC_APPLY = "playlist_sync_apply"
    FULL_SYNC = "full_sync"

    @classmethod
    def from_stored(cls, value: str) -> TaskKind:
        """Decode a persisted kind, including legacy pre-rename sync names."""
        legacy = {
            "sync_plan": cls.CATALOG_SYNC_PLAN,
            "sync_apply": cls.CATALOG_SYNC_APPLY,
        }
        mapped = legacy.get(value)
        return mapped if mapped is not None else cls(value)

    @property
    def payload_version(self) -> int:
        """Serialized payload version required by this task kind."""
        if self is TaskKind.CATALOG_SCAN:
            return CATALOG_PAYLOAD_VERSION
        if self is TaskKind.PLAYLIST_SCAN:
            return PLAYLIST_PAYLOAD_VERSION
        if self is TaskKind.MATCHING:
            return MATCHING_PAYLOAD_VERSION
        if self in (TaskKind.CATALOG_SYNC_PLAN, TaskKind.CATALOG_SYNC_APPLY):
            return SYNC_PAYLOAD_VERSION
        if self in (TaskKind.PLAYLIST_DISCOVER, TaskKind.PLAYLIST_SYNC_PLAN, TaskKind.PLAYLIST_SYNC_APPLY):
            return PLAYLIST_SYNC_PAYLOAD_VERSION
        if self is TaskKind.FULL_SYNC:
            return FULL_SYNC_PAYLOAD_VERSION
        return PAYLOAD_VERSION


class TaskState(StrEnum):
    """Lifecycle of a journal entry."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"

    @property
    def terminal(self) -> bool:
        """Terminal states are immutable."""
        return self not in (TaskState.PENDING, TaskState.RUNNING)


_ALLOWED: dict[TaskState, frozenset[TaskState]] = {
    TaskState.PENDING: frozenset({TaskState.RUNNING, TaskState.CANCELLED, TaskState.INTERRUPTED}),
    TaskState.RUNNING: frozenset({TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED, TaskState.INTERRUPTED}),
}


def ensure_transition(current: TaskState, target: TaskState) -> None:
    """Raise when `current -> target` is not allowed. `INTERRUPTED` is for recovery only."""
    if target not in _ALLOWED.get(current, frozenset()):
        raise InvalidTaskTransitionError(f"task cannot move from {current.value} to {target.value}")


class TaskEventType(StrEnum):
    """Durable journal event types; progress is deliberately not an event."""

    CREATED = "created"
    STARTED = "started"
    CANCEL_REQUESTED = "cancel_requested"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


@dataclass(frozen=True, slots=True)
class TaskContext:
    """What was asked for: device, root mapping and effective options. No secrets."""

    device_id: DeviceId
    device_name: str
    device_kind: DeviceKind
    roots: tuple[tuple[str, str], ...]
    excluded: tuple[tuple[str, str], ...]
    options: ScanOptions
    fingerprint: str
    scope: str = "full"

    def __post_init__(self) -> None:
        object.__setattr__(self, "roots", tuple(self.roots))
        object.__setattr__(self, "excluded", tuple(self.excluded))


@dataclass(frozen=True, slots=True)
class TaskProgress:
    """Monotonic aggregate counters; the total is unknown, so there is no percentage."""

    directories: int = 0
    files: int = 0
    issues: int = 0
    root: str | None = None
    path: str | None = None

    def __post_init__(self) -> None:
        if any(type(value) is not int or value < 0 for value in (self.directories, self.files, self.issues)):
            raise InvalidTaskDataError("progress counters must be non-negative integers")

    def merged(self, other: TaskProgress) -> TaskProgress:
        """Combine two observations so that no counter ever decreases."""
        return TaskProgress(
            directories=max(self.directories, other.directories),
            files=max(self.files, other.files),
            issues=max(self.issues, other.issues),
            root=other.root,
            path=other.path,
        )


@dataclass(frozen=True, slots=True)
class TaskDiagnostic:
    """One bounded, escaped scan issue."""

    path: str
    kind: str
    message: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", bounded_text(self.path, MAX_ERROR_MESSAGE_LENGTH))
        object.__setattr__(self, "message", bounded_text(self.message, MAX_MESSAGE_LENGTH))


@dataclass(frozen=True, slots=True)
class TaskSummary:
    """Final counters of a finished scan.

    `complete` is separate from success: a partial scan is `succeeded` with
    `complete=False`. Only the first `MAX_DIAGNOSTICS` issues are kept.
    """

    directories: int
    files: int
    issues: int
    complete: bool
    duration_seconds: float
    diagnostics: tuple[TaskDiagnostic, ...] = ()
    dropped_diagnostics: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        if any(type(value) is not int or value < 0 for value in (self.directories, self.files, self.issues)):
            raise InvalidTaskDataError("summary counters must be non-negative integers")
        if not isinstance(self.complete, bool):
            raise InvalidTaskDataError("summary completeness must be a boolean")
        if self.dropped_diagnostics < 0 or self.duration_seconds < 0 or not math.isfinite(self.duration_seconds):
            raise InvalidTaskDataError("summary duration and dropped count must not be negative")
        if len(self.diagnostics) > MAX_DIAGNOSTICS:
            raise InvalidTaskDataError("too many stored diagnostics")


@dataclass(frozen=True, slots=True)
class TaskError:
    """Structured failure: a stable code plus a bounded message. Never a traceback."""

    code: str
    message: str

    def __post_init__(self) -> None:
        if not self.code:
            raise InvalidTaskDataError("task error code must not be empty")
        object.__setattr__(self, "message", bounded_text(self.message, MAX_ERROR_MESSAGE_LENGTH))


@dataclass(frozen=True, slots=True)
class TaskEventDraft:
    """An event to append; the repository assigns the per-task sequence."""

    event_type: TaskEventType
    timestamp: datetime
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "timestamp", ensure_utc(self.timestamp, "event timestamp"))
        if len(json.dumps(dict(self.payload), ensure_ascii=True)) > 8192:
            raise InvalidTaskDataError("journal event payload exceeds 8192 characters")
        object.__setattr__(self, "payload", MappingProxyType(deepcopy(dict(self.payload))))


@dataclass(frozen=True, slots=True)
class TaskEvent:
    """One durable journal event with a monotonic per-task sequence."""

    task_id: TaskId
    sequence: int
    timestamp: datetime
    event_type: TaskEventType
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "timestamp", ensure_utc(self.timestamp, "event timestamp"))
        object.__setattr__(self, "payload", MappingProxyType(deepcopy(dict(self.payload))))


@dataclass(frozen=True, slots=True)
class TaskCursor:
    """Keyset position in the newest-first task list."""

    created_at: datetime
    task_id: TaskId

    def encode(self) -> str:
        """Opaque URL-safe cursor text."""
        raw = json.dumps([self.created_at.isoformat(), self.task_id.value]).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii")

    @classmethod
    def decode(cls, text: str) -> TaskCursor:
        """Parse cursor text produced by `encode`."""
        try:
            created, task_id = json.loads(base64.urlsafe_b64decode(text.encode("ascii")))
            return cls(created_at=ensure_utc(datetime.fromisoformat(created), "cursor"), task_id=TaskId(task_id))
        except (ValueError, TypeError, binascii.Error, InvalidTaskDataError) as exc:
            raise InvalidCursorError("invalid pagination cursor") from exc


@dataclass(frozen=True, slots=True)
class TaskPage:
    """One page of tasks, newest first, with an optional continuation cursor."""

    items: tuple[TaskRecord, ...]
    next_cursor: TaskCursor | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "items", tuple(self.items))


__all__ = [
    "CATALOG_PAYLOAD_VERSION",
    "FULL_SYNC_PAYLOAD_VERSION",
    "MATCHING_PAYLOAD_VERSION",
    "MAX_CATALOG_BATCH",
    "MAX_DIAGNOSTICS",
    "MAX_ERROR_MESSAGE_LENGTH",
    "MAX_MESSAGE_LENGTH",
    "MAX_PAGE_SIZE",
    "PAYLOAD_VERSION",
    "PLAYLIST_PAYLOAD_VERSION",
    "PLAYLIST_SYNC_PAYLOAD_VERSION",
    "SYNC_PAYLOAD_VERSION",
    "TaskContext",
    "TaskCursor",
    "TaskDiagnostic",
    "TaskError",
    "TaskEvent",
    "TaskEventDraft",
    "TaskEventType",
    "TaskId",
    "TaskKind",
    "TaskPage",
    "TaskProgress",
    "TaskState",
    "TaskSummary",
    "bounded_text",
    "ensure_transition",
    "ensure_utc",
    "escape_control",
]
