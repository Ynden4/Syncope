"""Matching task DTOs."""

from __future__ import annotations

import math
from dataclasses import dataclass

from syncope.application.dto.tasks.base import MAX_DIAGNOSTICS, TaskDiagnostic
from syncope.application.errors import InvalidTaskDataError
from syncope.domain.devices.models import DeviceId, DeviceKind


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


__all__ = ["MatchingTaskContext", "MatchingTaskProgress", "MatchingTaskSummary"]
