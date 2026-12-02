"""Audio synchronization task DTOs."""

from __future__ import annotations

import math
from dataclasses import dataclass

from syncope.application.dto.tasks.base import TaskDiagnostic
from syncope.application.errors import InvalidTaskDataError
from syncope.domain.devices.models import DeviceId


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
    deletes_total: int = 0
    deletes_completed: int = 0
    deletes_failed: int = 0
    deletes_uncertain: int = 0

    def __post_init__(self) -> None:
        values = (
            self.actions_total,
            self.completed,
            self.failed,
            self.uncertain,
            self.conflicts,
            self.deletes_total,
            self.deletes_completed,
            self.deletes_failed,
            self.deletes_uncertain,
        )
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
            deletes_total=max(self.deletes_total, other.deletes_total),
            deletes_completed=max(self.deletes_completed, other.deletes_completed),
            deletes_failed=max(self.deletes_failed, other.deletes_failed),
            deletes_uncertain=max(self.deletes_uncertain, other.deletes_uncertain),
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
    copies_total: int = 0
    copies_completed: int = 0
    copies_failed: int = 0
    copies_uncertain: int = 0
    deletes_total: int = 0
    deletes_completed: int = 0
    deletes_failed: int = 0
    deletes_uncertain: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        object.__setattr__(self, "delete_previews", tuple(self.delete_previews))
        values = (
            self.actions_total,
            self.completed,
            self.failed,
            self.uncertain,
            self.conflicts,
            self.copies_total,
            self.copies_completed,
            self.copies_failed,
            self.copies_uncertain,
            self.deletes_total,
            self.deletes_completed,
            self.deletes_failed,
            self.deletes_uncertain,
        )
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


__all__ = ["SyncTaskContext", "SyncTaskProgress", "SyncTaskSummary"]
