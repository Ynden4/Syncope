"""Full-sync task DTOs (ADR-0033)."""

from __future__ import annotations

import math
from dataclasses import dataclass

from syncope.application.dto.tasks.base import TaskDiagnostic
from syncope.application.errors import InvalidTaskDataError
from syncope.domain.devices.models import DeviceId


@dataclass(frozen=True, slots=True)
class FullSyncTaskContext:
    """Frozen full-sync request; every scope decision is persisted before I/O."""

    left_device_id: DeviceId
    right_device_id: DeviceId
    plan_id: str
    catalog_plan_id: str
    playlist_plan_id: str
    topology: str
    scope_policy: str
    slot: str | None = None
    pair_id: str | None = None
    playlist_pair_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.left_device_id, DeviceId) or not isinstance(self.right_device_id, DeviceId):
            raise InvalidTaskDataError("full-sync device ids must be DeviceId values")
        if self.left_device_id == self.right_device_id:
            raise InvalidTaskDataError("full sync requires two different devices")
        for name, value in (
            ("plan_id", self.plan_id),
            ("catalog_plan_id", self.catalog_plan_id),
            ("playlist_plan_id", self.playlist_plan_id),
        ):
            if not isinstance(value, str) or not value.strip():
                raise InvalidTaskDataError(f"full-sync {name} must be a non-empty string")
        if self.topology not in ("master_pc", "master_android", "bidirectional"):
            raise InvalidTaskDataError("full-sync topology is invalid")
        if self.scope_policy not in ("device", "catalog_scope"):
            raise InvalidTaskDataError("full-sync scope policy is invalid")
        if self.slot is not None and (not isinstance(self.slot, str) or not self.slot.strip()):
            raise InvalidTaskDataError("full-sync slot must be a non-empty string or None")
        optional_values: tuple[tuple[str, str | None], ...] = (
            ("pair_id", self.pair_id),
            ("playlist_pair_id", self.playlist_pair_id),
        )
        for optional_name, optional_value in optional_values:
            if optional_value is not None and (not isinstance(optional_value, str) or not optional_value.strip()):
                raise InvalidTaskDataError(f"full-sync {optional_name} must be a non-empty string or None")


@dataclass(frozen=True, slots=True)
class FullSyncTaskProgress:
    """Monotonic counters across the catalog, playlist and deletion phases."""

    actions_total: int = 0
    completed: int = 0
    failed: int = 0
    uncertain: int = 0
    catalog_copies_done: int = 0
    playlist_writes_done: int = 0
    purges_done: int = 0
    playlist_deletes_done: int = 0
    unlinks_done: int = 0
    deleted_tracks: int = 0

    def __post_init__(self) -> None:
        values = (
            self.actions_total,
            self.completed,
            self.failed,
            self.uncertain,
            self.catalog_copies_done,
            self.playlist_writes_done,
            self.purges_done,
            self.playlist_deletes_done,
            self.unlinks_done,
            self.deleted_tracks,
        )
        if any(type(value) is not int or value < 0 for value in values):
            raise InvalidTaskDataError("full-sync progress counters must be non-negative integers")
        if self.completed + self.failed + self.uncertain > self.actions_total:
            raise InvalidTaskDataError("full-sync action counters exceed the total")
        if self.purges_done + self.playlist_deletes_done + self.unlinks_done > self.completed:
            raise InvalidTaskDataError("full-sync deletion counters exceed completed actions")

    def merged(self, other: FullSyncTaskProgress) -> FullSyncTaskProgress:
        """Monotonic merge between snapshots."""
        return FullSyncTaskProgress(
            actions_total=max(self.actions_total, other.actions_total),
            completed=max(self.completed, other.completed),
            failed=max(self.failed, other.failed),
            uncertain=max(self.uncertain, other.uncertain),
            catalog_copies_done=max(self.catalog_copies_done, other.catalog_copies_done),
            playlist_writes_done=max(self.playlist_writes_done, other.playlist_writes_done),
            purges_done=max(self.purges_done, other.purges_done),
            playlist_deletes_done=max(self.playlist_deletes_done, other.playlist_deletes_done),
            unlinks_done=max(self.unlinks_done, other.unlinks_done),
            deleted_tracks=max(self.deleted_tracks, other.deleted_tracks),
        )


@dataclass(frozen=True, slots=True)
class FullSyncTaskWarning:
    """One persisted deletion warning with its severity."""

    code: str
    severity: str
    message: str

    def __post_init__(self) -> None:
        if not isinstance(self.code, str) or not self.code:
            raise InvalidTaskDataError("a full-sync warning code must be non-empty")
        if self.severity not in ("info", "partial"):
            raise InvalidTaskDataError("a full-sync warning severity must be info or partial")
        if not isinstance(self.message, str) or not self.message:
            raise InvalidTaskDataError("a full-sync warning message must be non-empty")


@dataclass(frozen=True, slots=True)
class FullSyncTaskSummary:
    """Final counters, deletion facts and bounded diagnostics."""

    actions_total: int
    completed: int
    failed: int
    uncertain: int
    complete: bool
    partial: bool
    duration_seconds: float
    catalog_copies_done: int = 0
    playlist_writes_done: int = 0
    purges_done: int = 0
    playlist_deletes_done: int = 0
    unlinks_done: int = 0
    deleted_tracks: int = 0
    merged_tracks: int = 0
    preserved_tracks: int = 0
    plan_id: str | None = None
    warnings: tuple[FullSyncTaskWarning, ...] = ()
    diagnostics: tuple[TaskDiagnostic, ...] = ()
    dropped_diagnostics: int = 0
    blocked: bool = False
    requires_new_plan: bool = False
    failed_action_ids: tuple[int, ...] = ()
    uncertain_action_ids: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "warnings", tuple(self.warnings))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        object.__setattr__(self, "failed_action_ids", tuple(self.failed_action_ids))
        object.__setattr__(self, "uncertain_action_ids", tuple(self.uncertain_action_ids))
        values = (
            self.actions_total,
            self.completed,
            self.failed,
            self.uncertain,
            self.catalog_copies_done,
            self.playlist_writes_done,
            self.purges_done,
            self.playlist_deletes_done,
            self.unlinks_done,
            self.deleted_tracks,
            self.merged_tracks,
            self.preserved_tracks,
        )
        if any(type(value) is not int or value < 0 for value in values):
            raise InvalidTaskDataError("full-sync summary counters must be non-negative integers")
        if self.completed + self.failed + self.uncertain > self.actions_total:
            raise InvalidTaskDataError("full-sync action counters exceed the total")
        if self.purges_done + self.playlist_deletes_done + self.unlinks_done > self.completed:
            raise InvalidTaskDataError("full-sync deletion counters exceed completed actions")
        if not isinstance(self.complete, bool) or not isinstance(self.partial, bool):
            raise InvalidTaskDataError("full-sync summary flags must be booleans")
        if self.partial and self.complete:
            raise InvalidTaskDataError("a partial full-sync summary cannot be complete")
        if self.duration_seconds < 0 or not math.isfinite(self.duration_seconds):
            raise InvalidTaskDataError("full-sync duration must be finite and non-negative")
        if type(self.dropped_diagnostics) is not int or self.dropped_diagnostics < 0:
            raise InvalidTaskDataError("full-sync dropped diagnostics must be non-negative")
        if self.plan_id is not None and (not isinstance(self.plan_id, str) or not self.plan_id.strip()):
            raise InvalidTaskDataError("full-sync summary plan id must be non-empty or None")
        if any(type(item) is not FullSyncTaskWarning for item in self.warnings):
            raise InvalidTaskDataError("full-sync warnings must be FullSyncTaskWarning values")
        if not isinstance(self.blocked, bool) or not isinstance(self.requires_new_plan, bool):
            raise InvalidTaskDataError("full-sync summary flags must be booleans")
        for name, ids in (
            ("failed_action_ids", self.failed_action_ids),
            ("uncertain_action_ids", self.uncertain_action_ids),
        ):
            if any(type(item) is not int or item < 0 for item in ids):
                raise InvalidTaskDataError(f"full-sync {name} must be non-negative integers")
            if len(ids) != len(set(ids)):
                raise InvalidTaskDataError(f"full-sync {name} must be unique")


__all__ = [
    "FullSyncTaskContext",
    "FullSyncTaskProgress",
    "FullSyncTaskSummary",
    "FullSyncTaskWarning",
]
