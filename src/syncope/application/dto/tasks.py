"""Task journal DTOs: identity, state machine, records, progress and summaries (ADR-0026).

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
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from syncope.application.dto.catalog import DEFAULT_ANDROID_METADATA_MAX_BYTES
from syncope.application.dto.devices import ScanOptions
from syncope.application.errors import (
    InvalidCursorError,
    InvalidTaskDataError,
    InvalidTaskTransitionError,
)
from syncope.domain.catalog.models import AndroidMetadataMode, TagMode
from syncope.domain.devices.models import DeviceId, DeviceKind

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
    SYNC_PLAN = "sync_plan"
    SYNC_APPLY = "sync_apply"
    PLAYLIST_DISCOVER = "playlist_discover"
    PLAYLIST_SYNC_PLAN = "playlist_sync_plan"
    PLAYLIST_SYNC_APPLY = "playlist_sync_apply"

    @property
    def payload_version(self) -> int:
        """Serialized payload version required by this task kind."""
        if self is TaskKind.CATALOG_SCAN:
            return CATALOG_PAYLOAD_VERSION
        if self is TaskKind.PLAYLIST_SCAN:
            return PLAYLIST_PAYLOAD_VERSION
        if self is TaskKind.MATCHING:
            return MATCHING_PAYLOAD_VERSION
        if self in (TaskKind.SYNC_PLAN, TaskKind.SYNC_APPLY):
            return SYNC_PAYLOAD_VERSION
        if self in (TaskKind.PLAYLIST_DISCOVER, TaskKind.PLAYLIST_SYNC_PLAN, TaskKind.PLAYLIST_SYNC_APPLY):
            return PLAYLIST_SYNC_PAYLOAD_VERSION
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
class CatalogTaskContext:
    """Effective catalog scan request; no secrets and no device serials."""

    device_id: DeviceId
    device_name: str
    device_kind: DeviceKind
    roots: tuple[tuple[str, str], ...]
    excluded: tuple[tuple[str, str], ...]
    audio_extensions: tuple[str, ...]
    fast_hash_bytes: int | None
    full_hash_enabled: bool
    batch_size: int
    max_cache_bytes: int
    max_file_bytes: int
    fingerprint: str
    scope: str = "library"
    tag_mode: TagMode = TagMode.NORMAL
    android_metadata_mode: AndroidMetadataMode = AndroidMetadataMode.FULL
    android_metadata_max_bytes: int = DEFAULT_ANDROID_METADATA_MAX_BYTES

    def __post_init__(self) -> None:
        object.__setattr__(self, "roots", tuple(self.roots))
        object.__setattr__(self, "excluded", tuple(self.excluded))
        object.__setattr__(self, "audio_extensions", tuple(self.audio_extensions))
        if not self.audio_extensions:
            raise InvalidTaskDataError("catalog context requires at least one audio extension")
        if self.fast_hash_bytes is not None and (type(self.fast_hash_bytes) is not int or self.fast_hash_bytes <= 0):
            raise InvalidTaskDataError("fast hash size must be a positive integer or None")
        for name, value in (
            ("batch_size", self.batch_size),
            ("max_cache_bytes", self.max_cache_bytes),
            ("max_file_bytes", self.max_file_bytes),
            ("android_metadata_max_bytes", self.android_metadata_max_bytes),
        ):
            if type(value) is not int or value <= 0:
                raise InvalidTaskDataError(f"{name} must be a positive integer")
        if self.batch_size > MAX_CATALOG_BATCH:
            raise InvalidTaskDataError(f"batch_size must not exceed {MAX_CATALOG_BATCH}")
        if not isinstance(self.tag_mode, TagMode):
            raise InvalidTaskDataError("tag_mode must be a TagMode")
        if not isinstance(self.android_metadata_mode, AndroidMetadataMode):
            raise InvalidTaskDataError("android_metadata_mode must be an AndroidMetadataMode")


@dataclass(frozen=True, slots=True)
class CatalogTaskProgress:
    """Monotonic catalog counters committed atomically with each track batch."""

    scanned: int = 0
    eligible: int = 0
    processed: int = 0
    created: int = 0
    updated: int = 0
    skipped: int = 0
    metadata_errors: int = 0
    hash_errors: int = 0
    path: str | None = None

    def __post_init__(self) -> None:
        counters = (
            self.scanned,
            self.eligible,
            self.processed,
            self.created,
            self.updated,
            self.skipped,
            self.metadata_errors,
            self.hash_errors,
        )
        if any(type(value) is not int or value < 0 for value in counters):
            raise InvalidTaskDataError("catalog progress counters must be non-negative integers")

    def merged(self, other: CatalogTaskProgress) -> CatalogTaskProgress:
        """Combine two observations so that no counter ever decreases."""
        return CatalogTaskProgress(
            scanned=max(self.scanned, other.scanned),
            eligible=max(self.eligible, other.eligible),
            processed=max(self.processed, other.processed),
            created=max(self.created, other.created),
            updated=max(self.updated, other.updated),
            skipped=max(self.skipped, other.skipped),
            metadata_errors=max(self.metadata_errors, other.metadata_errors),
            hash_errors=max(self.hash_errors, other.hash_errors),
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
class CatalogTaskSummary:
    """Final catalog counters; `complete` means enumeration and processing were clean."""

    scanned: int
    eligible: int
    processed: int
    created: int
    updated: int
    skipped: int
    metadata_errors: int
    hash_errors: int
    complete: bool
    duration_seconds: float
    diagnostics: tuple[TaskDiagnostic, ...] = ()
    dropped_diagnostics: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        counters = (
            self.scanned,
            self.eligible,
            self.processed,
            self.created,
            self.updated,
            self.skipped,
            self.metadata_errors,
            self.hash_errors,
        )
        if any(type(value) is not int or value < 0 for value in counters):
            raise InvalidTaskDataError("catalog summary counters must be non-negative integers")
        if not isinstance(self.complete, bool):
            raise InvalidTaskDataError("summary completeness must be a boolean")
        if self.dropped_diagnostics < 0 or self.duration_seconds < 0 or not math.isfinite(self.duration_seconds):
            raise InvalidTaskDataError("summary duration and dropped count must not be negative")
        if len(self.diagnostics) > MAX_DIAGNOSTICS:
            raise InvalidTaskDataError("too many stored diagnostics")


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


@dataclass(frozen=True, slots=True)
class MatchingTaskContext:
    """Effective matching request; device ids and fingerprints only, no raw paths."""

    local_device_id: DeviceId
    remote_device_id: DeviceId
    local_kind: DeviceKind
    remote_kind: DeviceKind
    scope_fingerprint: str
    policy_fingerprint: str
    accept_score: float | None
    active_rule_count: int
    algorithm_version: int
    pair_id: str | None = None
    pair_slot: str | None = None
    scope: str = "device"

    def __post_init__(self) -> None:
        if self.local_device_id == self.remote_device_id:
            raise InvalidTaskDataError("matching requires two different devices")
        if not isinstance(self.local_kind, DeviceKind) or not isinstance(self.remote_kind, DeviceKind):
            raise InvalidTaskDataError("matching device kinds must be DeviceKind values")
        for name, value in (
            ("scope_fingerprint", self.scope_fingerprint),
            ("policy_fingerprint", self.policy_fingerprint),
        ):
            if not isinstance(value, str) or not value.strip():
                raise InvalidTaskDataError(f"{name} must be a non-empty string")
        if self.accept_score is not None and (
            isinstance(self.accept_score, bool)
            or not isinstance(self.accept_score, (int, float))
            or not 0 <= float(self.accept_score) <= 1
        ):
            raise InvalidTaskDataError("accept_score must be a finite number in [0, 1] or None")
        if type(self.active_rule_count) is not int or self.active_rule_count < 1:
            raise InvalidTaskDataError("matching requires at least one active rule")
        if type(self.algorithm_version) is not int or self.algorithm_version < 1:
            raise InvalidTaskDataError("matching algorithm version must be a positive integer")
        if self.pair_id is not None and (not isinstance(self.pair_id, str) or not self.pair_id.strip()):
            raise InvalidTaskDataError("matching pair id must be a non-empty string or None")
        if self.pair_slot is not None and (not isinstance(self.pair_slot, str) or not self.pair_slot.strip()):
            raise InvalidTaskDataError("matching pair slot must be a non-empty string or None")
        if self.scope not in ("device", "pair"):
            raise InvalidTaskDataError("matching scope must be 'device' or 'pair'")


_MATCHING_COUNTERS = (
    "local_loaded",
    "remote_loaded",
    "rule_checks",
    "candidate_pairs",
    "accepted",
    "rejected",
    "unmatched_local",
    "unmatched_remote",
)


@dataclass(frozen=True, slots=True)
class SyncTaskContext:
    """Frozen two-device request and plan fingerprints."""

    left_device_id: DeviceId
    right_device_id: DeviceId
    topology: str
    structure_mode: str
    leader_device_id: DeviceId | None
    pair_id: str | None
    slot: str | None
    plan_id: str
    source_fingerprint: str | None
    target_fingerprint: str | None
    config_fingerprint: str
    algorithm_version: int = 1

    def __post_init__(self) -> None:
        if self.left_device_id == self.right_device_id:
            raise InvalidTaskDataError("sync requires two different devices")
        for name, value in (
            ("topology", self.topology),
            ("structure_mode", self.structure_mode),
            ("plan_id", self.plan_id),
            ("config_fingerprint", self.config_fingerprint),
        ):
            if not isinstance(value, str) or not value.strip():
                raise InvalidTaskDataError(f"sync {name} must be non-empty")
        if self.source_fingerprint is not None and (
            not isinstance(self.source_fingerprint, str) or not self.source_fingerprint.strip()
        ):
            raise InvalidTaskDataError("sync source_fingerprint must be a non-empty string or None")
        if self.target_fingerprint is not None and (
            not isinstance(self.target_fingerprint, str) or not self.target_fingerprint.strip()
        ):
            raise InvalidTaskDataError("sync target_fingerprint must be a non-empty string or None")
        if type(self.algorithm_version) is not int or self.algorithm_version < 1:
            raise InvalidTaskDataError("sync algorithm version must be positive")


@dataclass(frozen=True, slots=True)
class SyncTaskProgress:
    """Monotonic physical action counters."""

    actions_total: int = 0
    completed: int = 0
    failed: int = 0
    uncertain: int = 0
    conflicts: int = 0

    def __post_init__(self) -> None:
        values = (self.actions_total, self.completed, self.failed, self.uncertain, self.conflicts)
        if any(type(value) is not int or value < 0 for value in values):
            raise InvalidTaskDataError("sync progress counters must be non-negative integers")
        if self.completed + self.failed + self.uncertain > self.actions_total:
            raise InvalidTaskDataError("sync action counters exceed total")

    def merged(self, other: SyncTaskProgress) -> SyncTaskProgress:
        """Monotonic merge; counters never move backwards between snapshots."""
        return SyncTaskProgress(
            actions_total=max(self.actions_total, other.actions_total),
            completed=max(self.completed, other.completed),
            failed=max(self.failed, other.failed),
            uncertain=max(self.uncertain, other.uncertain),
            conflicts=max(self.conflicts, other.conflicts),
        )


@dataclass(frozen=True, slots=True)
class SyncTaskSummary:
    """Final dry/apply action counters."""

    actions_total: int
    completed: int
    failed: int
    uncertain: int
    conflicts: int
    complete: bool
    duration_seconds: float
    diagnostics: tuple[TaskDiagnostic, ...] = ()
    dropped_diagnostics: int = 0
    plan_id: str | None = None
    plan_fingerprint: str | None = None
    delete_previews: tuple[str, ...] = ()
    blocked: bool = False
    requires_new_plan: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        object.__setattr__(self, "delete_previews", tuple(self.delete_previews))
        values = (self.actions_total, self.completed, self.failed, self.uncertain, self.conflicts)
        if any(type(value) is not int or value < 0 for value in values):
            raise InvalidTaskDataError("sync summary counters must be non-negative integers")
        if self.completed + self.failed + self.uncertain > self.actions_total:
            raise InvalidTaskDataError("sync action counters exceed total")
        if not isinstance(self.complete, bool) or self.duration_seconds < 0 or not math.isfinite(self.duration_seconds):
            raise InvalidTaskDataError("sync summary completeness and duration are invalid")
        if type(self.dropped_diagnostics) is not int or self.dropped_diagnostics < 0:
            raise InvalidTaskDataError("sync dropped diagnostics must be non-negative")
        for name, value in (("plan_id", self.plan_id), ("plan_fingerprint", self.plan_fingerprint)):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise InvalidTaskDataError(f"sync summary {name} must be a non-empty string or None")
        if any(not isinstance(item, str) or not item for item in self.delete_previews):
            raise InvalidTaskDataError("sync delete previews must be non-empty strings")
        if not isinstance(self.blocked, bool) or not isinstance(self.requires_new_plan, bool):
            raise InvalidTaskDataError("sync summary flags must be booleans")


@dataclass(frozen=True, slots=True)
class MatchingTaskProgress:
    """Monotonic matching counters; accepted/rejected may lag candidate_pairs."""

    local_loaded: int = 0
    remote_loaded: int = 0
    rule_checks: int = 0
    candidate_pairs: int = 0
    accepted: int = 0
    rejected: int = 0
    unmatched_local: int = 0
    unmatched_remote: int = 0

    def __post_init__(self) -> None:
        values = tuple(getattr(self, name) for name in _MATCHING_COUNTERS)
        if any(type(value) is not int or value < 0 for value in values):
            raise InvalidTaskDataError("matching progress counters must be non-negative integers")
        if self.accepted + self.rejected > self.candidate_pairs:
            raise InvalidTaskDataError("matching accepted + rejected must not exceed candidate_pairs")
        if self.unmatched_local > self.local_loaded or self.unmatched_remote > self.remote_loaded:
            raise InvalidTaskDataError("matching unmatched counters must not exceed loaded tracks")

    def merged(self, other: MatchingTaskProgress) -> MatchingTaskProgress:
        """Combine two observations so that no counter ever decreases."""
        return MatchingTaskProgress(
            **{name: max(getattr(self, name), getattr(other, name)) for name in _MATCHING_COUNTERS}
        )


@dataclass(frozen=True, slots=True)
class MatchingTaskSummary:
    """Final matching counters; `complete` means the loaded DB snapshot was fully processed."""

    local_loaded: int
    remote_loaded: int
    rule_checks: int
    candidate_pairs: int
    accepted: int
    rejected: int
    unmatched_local: int
    unmatched_remote: int
    complete: bool
    duration_seconds: float
    diagnostics: tuple[TaskDiagnostic, ...] = ()
    dropped_diagnostics: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        values = (*tuple(getattr(self, name) for name in _MATCHING_COUNTERS), self.dropped_diagnostics)
        if any(type(value) is not int or value < 0 for value in values):
            raise InvalidTaskDataError("matching summary counters must be non-negative integers")
        if self.accepted + self.rejected != self.candidate_pairs:
            raise InvalidTaskDataError("matching accepted + rejected must equal candidate_pairs")
        if self.unmatched_local > self.local_loaded or self.unmatched_remote > self.remote_loaded:
            raise InvalidTaskDataError("matching unmatched counters must not exceed loaded tracks")
        if not isinstance(self.complete, bool):
            raise InvalidTaskDataError("matching summary completeness must be a boolean")
        if (
            isinstance(self.duration_seconds, bool)
            or not isinstance(self.duration_seconds, (int, float))
            or self.duration_seconds < 0
            or not math.isfinite(float(self.duration_seconds))
        ):
            raise InvalidTaskDataError("matching summary duration must be a finite non-negative number")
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
class TaskRecord:
    """Current durable state of one task."""

    task_id: TaskId
    kind: TaskKind
    device_id: DeviceId
    state: TaskState
    version: int
    created_at: datetime
    updated_at: datetime
    context: (
        TaskContext
        | CatalogTaskContext
        | PlaylistTaskContext
        | MatchingTaskContext
        | SyncTaskContext
        | PlaylistSyncTaskContext
    )
    started_at: datetime | None = None
    finished_at: datetime | None = None
    progress: (
        TaskProgress
        | CatalogTaskProgress
        | PlaylistTaskProgress
        | MatchingTaskProgress
        | SyncTaskProgress
        | PlaylistSyncTaskProgress
        | None
    ) = None
    summary: (
        TaskSummary
        | CatalogTaskSummary
        | PlaylistTaskSummary
        | MatchingTaskSummary
        | SyncTaskSummary
        | PlaylistSyncTaskSummary
        | None
    ) = None
    error: TaskError | None = None
    payload_version: int = PAYLOAD_VERSION

    def __post_init__(self) -> None:
        if type(self.version) is not int or self.version < 1:
            raise InvalidTaskDataError("task version must be a positive integer")
        if type(self.payload_version) is not int or self.payload_version != self.kind.payload_version:
            raise InvalidTaskDataError("unsupported task payload version for this task kind")
        if self.kind is TaskKind.CATALOG_SCAN:
            if not isinstance(self.context, CatalogTaskContext):
                raise InvalidTaskDataError("catalog tasks require a catalog context")
            if self.progress is not None and not isinstance(self.progress, CatalogTaskProgress):
                raise InvalidTaskDataError("catalog tasks require catalog progress")
            if self.summary is not None and not isinstance(self.summary, CatalogTaskSummary):
                raise InvalidTaskDataError("catalog tasks require a catalog summary")
        elif self.kind is TaskKind.PLAYLIST_SCAN:
            if not isinstance(self.context, PlaylistTaskContext):
                raise InvalidTaskDataError("playlist tasks require a playlist context")
            if self.progress is not None and not isinstance(self.progress, PlaylistTaskProgress):
                raise InvalidTaskDataError("playlist tasks require playlist progress")
            if self.summary is not None and not isinstance(self.summary, PlaylistTaskSummary):
                raise InvalidTaskDataError("playlist tasks require a playlist summary")
        elif self.kind is TaskKind.MATCHING:
            if not isinstance(self.context, MatchingTaskContext):
                raise InvalidTaskDataError("matching tasks require a matching context")
            if self.progress is not None and not isinstance(self.progress, MatchingTaskProgress):
                raise InvalidTaskDataError("matching tasks require matching progress")
            if self.summary is not None and not isinstance(self.summary, MatchingTaskSummary):
                raise InvalidTaskDataError("matching tasks require a matching summary")
        elif self.kind in (TaskKind.PLAYLIST_DISCOVER, TaskKind.PLAYLIST_SYNC_PLAN, TaskKind.PLAYLIST_SYNC_APPLY):
            if not isinstance(self.context, PlaylistSyncTaskContext):
                raise InvalidTaskDataError("playlist sync tasks require a playlist sync context")
            if self.progress is not None and not isinstance(self.progress, PlaylistSyncTaskProgress):
                raise InvalidTaskDataError("playlist sync tasks require sync progress")
            if self.summary is not None and not isinstance(self.summary, PlaylistSyncTaskSummary):
                raise InvalidTaskDataError("playlist sync tasks require a sync summary")
            if self.kind is TaskKind.PLAYLIST_DISCOVER:
                if not self.context.save or self.context.plan_id is not None:
                    raise InvalidTaskDataError("playlist discovery tasks require save=true and no plan id")
            elif self.kind is TaskKind.PLAYLIST_SYNC_PLAN:
                if self.context.save or self.context.plan_id is not None:
                    raise InvalidTaskDataError("playlist planning tasks require save=false and no plan id")
            elif self.context.save or self.context.plan_id is None:
                raise InvalidTaskDataError("playlist apply tasks require save=false and a plan id")
        elif self.kind in (TaskKind.SYNC_PLAN, TaskKind.SYNC_APPLY):
            if not isinstance(self.context, SyncTaskContext):
                raise InvalidTaskDataError("sync tasks require a sync context")
            if self.progress is not None and not isinstance(self.progress, SyncTaskProgress):
                raise InvalidTaskDataError("sync tasks require sync progress")
            if self.summary is not None and not isinstance(self.summary, SyncTaskSummary):
                raise InvalidTaskDataError("sync tasks require sync summary")
            if self.kind is TaskKind.SYNC_APPLY and (
                self.context.source_fingerprint is None or self.context.target_fingerprint is None
            ):
                raise InvalidTaskDataError("sync apply tasks require both sealed side fingerprints")
        else:
            if not isinstance(self.context, TaskContext):
                raise InvalidTaskDataError("device scans require a scan context")
            if self.progress is not None and not isinstance(self.progress, TaskProgress):
                raise InvalidTaskDataError("device scans require scan progress")
            if self.summary is not None and not isinstance(self.summary, TaskSummary):
                raise InvalidTaskDataError("device scans require a scan summary")
        object.__setattr__(self, "created_at", ensure_utc(self.created_at, "created_at"))
        object.__setattr__(self, "updated_at", ensure_utc(self.updated_at, "updated_at"))
        if self.started_at is not None:
            object.__setattr__(self, "started_at", ensure_utc(self.started_at, "started_at"))
        if self.finished_at is not None:
            object.__setattr__(self, "finished_at", ensure_utc(self.finished_at, "finished_at"))

    @property
    def complete(self) -> bool | None:
        """Completeness of the observation; `None` until a result exists."""
        return None if self.summary is None else self.summary.complete

    def _next(self, state: TaskState, now: datetime, **changes: Any) -> TaskRecord:
        ensure_transition(self.state, state)
        return replace(self, state=state, version=self.version + 1, updated_at=now, **changes)

    def start(self, now: datetime) -> TaskRecord:
        """`pending -> running`."""
        return self._next(TaskState.RUNNING, now, started_at=now)

    def succeed(
        self,
        now: datetime,
        summary: (
            TaskSummary
            | CatalogTaskSummary
            | PlaylistTaskSummary
            | MatchingTaskSummary
            | SyncTaskSummary
            | PlaylistSyncTaskSummary
        ),
    ) -> TaskRecord:
        """`running -> succeeded` with the final summary."""
        return self._next(TaskState.SUCCEEDED, now, finished_at=now, summary=summary)

    def fail(self, now: datetime, error: TaskError) -> TaskRecord:
        """`running -> failed`."""
        return self._next(TaskState.FAILED, now, finished_at=now, error=error)

    def cancel(self, now: datetime) -> TaskRecord:
        """`pending|running -> cancelled`."""
        return self._next(TaskState.CANCELLED, now, finished_at=now)

    def interrupt(self, now: datetime, error: TaskError) -> TaskRecord:
        """`pending|running -> interrupted` after the executor was lost."""
        return self._next(TaskState.INTERRUPTED, now, finished_at=now, error=error)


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


PLAYLIST_SYNC_PAYLOAD_VERSION = 1
"""Version of the playlist discovery/planning/apply payloads."""


@dataclass(frozen=True, slots=True)
class PlaylistSyncTaskContext:
    """Frozen playlist sync request shared by discover/plan/apply."""

    left_device_id: DeviceId
    right_device_id: DeviceId
    pair_id: str | None
    plan_id: str | None
    save: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.left_device_id, DeviceId) or not isinstance(self.right_device_id, DeviceId):
            raise InvalidTaskDataError("playlist sync device ids must be DeviceId values")
        if self.left_device_id == self.right_device_id:
            raise InvalidTaskDataError("playlist sync requires two different devices")
        if self.pair_id is not None and (not isinstance(self.pair_id, str) or not self.pair_id.strip()):
            raise InvalidTaskDataError("playlist sync pair id must be non-empty or None")
        if self.plan_id is not None and (not isinstance(self.plan_id, str) or not self.plan_id.strip()):
            raise InvalidTaskDataError("playlist sync plan id must be non-empty or None")
        if type(self.save) is not bool:
            raise InvalidTaskDataError("playlist sync save flag must be a boolean")


@dataclass(frozen=True, slots=True)
class PlaylistSyncTaskProgress:
    """Monotonic playlist sync counters; no per-entry paths."""

    pairs_total: int = 0
    pairs_done: int = 0
    writes_total: int = 0
    writes_done: int = 0
    blocked_pairs: int = 0
    duplicates_reported: int = 0
    duplicates_removed: int = 0
    merge_removed: int = 0
    failed: int = 0
    uncertain: int = 0

    def __post_init__(self) -> None:
        values = (
            self.pairs_total,
            self.pairs_done,
            self.writes_total,
            self.writes_done,
            self.blocked_pairs,
            self.duplicates_reported,
            self.duplicates_removed,
            self.merge_removed,
            self.failed,
            self.uncertain,
        )
        if any(type(value) is not int or value < 0 for value in values):
            raise InvalidTaskDataError("playlist sync progress counters must be non-negative integers")
        if self.pairs_done > self.pairs_total or self.writes_done > self.writes_total:
            raise InvalidTaskDataError("playlist sync progress counters exceed their totals")
        if self.blocked_pairs > self.pairs_total:
            raise InvalidTaskDataError("playlist sync blocked pairs exceed the total")

    def merged(self, other: PlaylistSyncTaskProgress) -> PlaylistSyncTaskProgress:
        """Monotonic merge; counters never move backwards."""
        return PlaylistSyncTaskProgress(
            pairs_total=max(self.pairs_total, other.pairs_total),
            pairs_done=max(self.pairs_done, other.pairs_done),
            writes_total=max(self.writes_total, other.writes_total),
            writes_done=max(self.writes_done, other.writes_done),
            blocked_pairs=max(self.blocked_pairs, other.blocked_pairs),
            duplicates_reported=max(self.duplicates_reported, other.duplicates_reported),
            duplicates_removed=max(self.duplicates_removed, other.duplicates_removed),
            merge_removed=max(self.merge_removed, other.merge_removed),
            failed=max(self.failed, other.failed),
            uncertain=max(self.uncertain, other.uncertain),
        )


@dataclass(frozen=True, slots=True)
class PlaylistSyncDiagnostic:
    """One bounded playlist sync issue with its pair device and source line."""

    code: str
    device_id: str | None
    line: int | None
    message: str

    def __post_init__(self) -> None:
        if not self.code:
            raise InvalidTaskDataError("playlist sync diagnostic code must not be empty")
        if self.device_id is not None and (not isinstance(self.device_id, str) or not self.device_id.strip()):
            raise InvalidTaskDataError("playlist sync diagnostic device id must be non-empty or None")
        if self.line is not None and (type(self.line) is not int or self.line < 1):
            raise InvalidTaskDataError("playlist sync diagnostic line must be positive or None")
        object.__setattr__(self, "message", bounded_text(self.message, MAX_MESSAGE_LENGTH))


@dataclass(frozen=True, slots=True)
class PlaylistSyncTaskSummary:
    """Final playlist sync counters, plan identity and bounded diagnostics."""

    pairs_total: int
    pairs_done: int = 0
    writes_total: int = 0
    writes_done: int = 0
    blocked_pairs: int = 0
    duplicates_reported: int = 0
    duplicates_removed: int = 0
    merge_removed: int = 0
    complete: bool = False
    duration_seconds: float = 0.0
    plan_id: str | None = None
    plan_sha256: str | None = None
    blocked: bool = False
    requires_new_plan: bool = False
    failed: int = 0
    uncertain: int = 0
    diagnostics: tuple[PlaylistSyncDiagnostic, ...] = ()
    dropped_diagnostics: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        values = (
            self.pairs_total,
            self.pairs_done,
            self.writes_total,
            self.writes_done,
            self.blocked_pairs,
            self.duplicates_reported,
            self.duplicates_removed,
            self.merge_removed,
            self.failed,
            self.uncertain,
            self.dropped_diagnostics,
        )
        if any(type(value) is not int or value < 0 for value in values):
            raise InvalidTaskDataError("playlist sync summary counters must be non-negative integers")
        if self.pairs_done > self.pairs_total or self.writes_done > self.writes_total:
            raise InvalidTaskDataError("playlist sync summary counters exceed their totals")
        if self.failed + self.uncertain > self.writes_total:
            raise InvalidTaskDataError("playlist sync failure counters exceed the write total")
        if (
            not isinstance(self.complete, bool)
            or not isinstance(self.blocked, bool)
            or not isinstance(self.requires_new_plan, bool)
        ):
            raise InvalidTaskDataError("playlist sync summary flags must be booleans")
        if self.duration_seconds < 0 or not math.isfinite(self.duration_seconds):
            raise InvalidTaskDataError("playlist sync duration must be finite and non-negative")
        if (self.plan_id is None) != (self.plan_sha256 is None):
            raise InvalidTaskDataError("playlist sync plan id and digest must be present together")
        if len(self.diagnostics) > MAX_DIAGNOSTICS:
            raise InvalidTaskDataError("too many stored diagnostics")


@dataclass(frozen=True, slots=True)
class PlaylistDiscoveryTaskContext:
    """Frozen automatic discovery request for two devices."""

    left_device_id: DeviceId
    right_device_id: DeviceId
    save: bool
    config_fingerprint: str
    algorithm_version: int = 1

    def __post_init__(self) -> None:
        if self.left_device_id == self.right_device_id:
            raise InvalidTaskDataError("playlist discovery requires two different devices")
        if type(self.save) is not bool:
            raise InvalidTaskDataError("playlist discovery save flag must be a boolean")
        if not isinstance(self.config_fingerprint, str) or not self.config_fingerprint.strip():
            raise InvalidTaskDataError("playlist discovery config fingerprint must be non-empty")
        if type(self.algorithm_version) is not int or self.algorithm_version < 1:
            raise InvalidTaskDataError("playlist discovery algorithm version must be positive")


@dataclass(frozen=True, slots=True)
class PlaylistDiscoveryTaskProgress:
    """Monotonic discovery counters."""

    left_headers: int = 0
    right_headers: int = 0
    comparisons: int = 0
    eligible: int = 0
    ambiguous: int = 0
    unverified: int = 0
    saved: int = 0

    def __post_init__(self) -> None:
        values = (
            self.left_headers,
            self.right_headers,
            self.comparisons,
            self.eligible,
            self.ambiguous,
            self.unverified,
            self.saved,
        )
        if any(type(value) is not int or value < 0 for value in values):
            raise InvalidTaskDataError("playlist discovery counters must be non-negative integers")

    def merged(self, other: PlaylistDiscoveryTaskProgress) -> PlaylistDiscoveryTaskProgress:
        """Monotonic merge; counters never move backwards."""
        return PlaylistDiscoveryTaskProgress(
            left_headers=max(self.left_headers, other.left_headers),
            right_headers=max(self.right_headers, other.right_headers),
            comparisons=max(self.comparisons, other.comparisons),
            eligible=max(self.eligible, other.eligible),
            ambiguous=max(self.ambiguous, other.ambiguous),
            unverified=max(self.unverified, other.unverified),
            saved=max(self.saved, other.saved),
        )


@dataclass(frozen=True, slots=True)
class PlaylistDiscoveryTaskSummary:
    """Final discovery counters and save result."""

    left_headers: int
    right_headers: int
    comparisons: int
    eligible: int
    ambiguous: int
    unverified: int
    saved: int
    complete: bool
    duration_seconds: float
    limit_hit: bool = False
    diagnostics: tuple[TaskDiagnostic, ...] = ()
    dropped_diagnostics: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        values = (
            self.left_headers,
            self.right_headers,
            self.comparisons,
            self.eligible,
            self.ambiguous,
            self.unverified,
            self.saved,
            self.dropped_diagnostics,
        )
        if any(type(value) is not int or value < 0 for value in values):
            raise InvalidTaskDataError("playlist discovery summary counters must be non-negative integers")
        if not isinstance(self.complete, bool) or not isinstance(self.limit_hit, bool):
            raise InvalidTaskDataError("playlist discovery summary flags must be booleans")
        if self.duration_seconds < 0 or not math.isfinite(self.duration_seconds):
            raise InvalidTaskDataError("playlist discovery duration must be finite and non-negative")
        if len(self.diagnostics) > MAX_DIAGNOSTICS:
            raise InvalidTaskDataError("too many stored diagnostics")
