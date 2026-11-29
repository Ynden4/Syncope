"""Playlist discovery and synchronization task DTOs."""

from __future__ import annotations

import math
from dataclasses import dataclass

from syncope.application.dto.tasks.base import (
    MAX_DIAGNOSTICS,
    MAX_MESSAGE_LENGTH,
    TaskDiagnostic,
    bounded_text,
)
from syncope.application.errors import InvalidTaskDataError
from syncope.domain.devices.models import DeviceId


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


__all__ = [
    "PlaylistDiscoveryTaskContext",
    "PlaylistDiscoveryTaskProgress",
    "PlaylistDiscoveryTaskSummary",
    "PlaylistSyncDiagnostic",
    "PlaylistSyncTaskContext",
    "PlaylistSyncTaskProgress",
    "PlaylistSyncTaskSummary",
]
