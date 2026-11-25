"""Application outcomes of sync planning and apply tasks (ADR-0030)."""

from __future__ import annotations

from dataclasses import dataclass

from syncope.application.dto.tasks import TaskError
from syncope.domain.sync.models import FrozenSyncPlan


@dataclass(frozen=True, slots=True)
class SyncPlanOutcome:
    """A sealed dry plan produced by the planning executor."""

    plan: FrozenSyncPlan
    apply_available: bool = True


@dataclass(frozen=True, slots=True)
class SyncApplyOutcome:
    """Terminal counters and diagnostics of one create-only apply."""

    completed: int = 0
    failed: int = 0
    uncertain: int = 0
    delete_previews: tuple[str, ...] = ()
    blocked: bool = False
    requires_new_plan: bool = False
    error: TaskError | None = None

    def __post_init__(self) -> None:
        for name, value in (
            ("completed", self.completed),
            ("failed", self.failed),
            ("uncertain", self.uncertain),
        ):
            if type(value) is not int or value < 0:
                raise ValueError(f"sync apply {name} must be a non-negative integer")
        object.__setattr__(self, "delete_previews", tuple(self.delete_previews))


__all__ = ["SyncApplyOutcome", "SyncPlanOutcome"]
