"""Typed failures of full-sync planning and execution (ADR-0033)."""

from __future__ import annotations

from syncope.exceptions import ApplicationError


class FullSyncError(ApplicationError):
    """Base class carrying a stable machine-readable code."""

    code = "full_sync_error"


class FullSyncPlanError(FullSyncError):
    """A full-sync payload is malformed, non-canonical or inconsistent."""


class FullSyncPlanningError(FullSyncError):
    """The request cannot be sealed without violating a safety rule."""

    code = "full_sync_planning_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class FullSyncPlanInvalidError(FullSyncError):
    """A stored artifact or in-memory composition is inconsistent."""

    code = "full_sync_plan_invalid"


class FullSyncPlanStaleError(FullSyncError):
    """The live world no longer matches the sealed plan."""

    code = "full_sync_plan_stale"


class FullSyncApplyError(FullSyncError):
    """A destructive phase failed or became uncertain."""

    code = "full_sync_apply_error"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        partial: bool = False,
    ) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        self.partial = partial


__all__ = [
    "FullSyncApplyError",
    "FullSyncError",
    "FullSyncPlanError",
    "FullSyncPlanInvalidError",
    "FullSyncPlanStaleError",
    "FullSyncPlanningError",
]
