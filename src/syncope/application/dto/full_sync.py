"""Application outcomes of full-sync planning and execution (ADR-0033)."""

from __future__ import annotations

from dataclasses import dataclass

from syncope.application.dto.tasks import FullSyncTaskProgress, FullSyncTaskSummary, TaskError


@dataclass(frozen=True, slots=True)
class FullSyncRunOutcome:
    """Terminal counters of one full-sync run."""

    summary: FullSyncTaskSummary
    progress: FullSyncTaskProgress
    plan_id: str
    error: TaskError | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.plan_id, str) or not self.plan_id:
            raise ValueError("a full-sync outcome requires a plan id")
        if self.error is not None and not isinstance(self.error, TaskError):
            raise ValueError("a full-sync outcome error must be a TaskError or None")


@dataclass(frozen=True, slots=True)
class FullSyncPrepareOutcome:
    """Pre-submission scope binding: catalog pair, playlist pairs and selection."""

    playlist_pairs: tuple[tuple[str, str], ...] = ()
    selected_playlist_pair_id: str | None = None
    slot: str | None = None
    pair_id: str | None = None


__all__ = ["FullSyncPrepareOutcome", "FullSyncRunOutcome"]
