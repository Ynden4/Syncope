"""Phase ordering of one durable full-sync run (ADR-0033)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from syncope.application.deletion.guards import GuardOutcome
from syncope.application.full_sync.deletion_executor import (
    DeletionExecutionReport,
    FullSyncDeletionExecutor,
)
from syncope.application.full_sync.errors import FullSyncApplyError
from syncope.application.full_sync.models import (
    FullSyncActionKind,
    FullSyncPhase,
    FullSyncPlan,
)

PhaseCallback = Callable[[], Awaitable[None]]
DeletionCallback = Callable[[FullSyncActionKind, int, GuardOutcome], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class FullSyncRunReport:
    """Terminal report of one run loop."""

    phases: tuple[FullSyncPhase, ...]
    completed_phases: tuple[FullSyncPhase, ...]
    stopped: bool = False
    error: FullSyncApplyError | None = None
    deleted_tracks: int = 0

    @property
    def ok(self) -> bool:
        return self.error is None and not self.stopped and FullSyncPhase.COMPLETE in self.completed_phases


class FullSyncOrchestrator:
    """Execute phases strictly in order; never start OmniDelete after a stop."""

    def __init__(
        self,
        deletion: FullSyncDeletionExecutor | Callable[[], FullSyncDeletionExecutor],
    ) -> None:
        self._deletion = deletion

    async def run(
        self,
        plan: FullSyncPlan,
        *,
        run_catalog_copy: PhaseCallback,
        run_playlist_write: PhaseCallback,
        run_database_cleanup: PhaseCallback,
        on_deletion_action: DeletionCallback | None = None,
        finalize_database: Callable[[], Awaitable[int]] | None = None,
        is_stopping: Callable[[], bool] = lambda: False,
    ) -> FullSyncRunReport:
        order = (
            FullSyncPhase.CATALOG_COPY,
            FullSyncPhase.PLAYLIST_WRITE,
            FullSyncPhase.OMNI_DELETE,
            FullSyncPhase.DATABASE_CLEANUP,
            FullSyncPhase.COMPLETE,
        )
        completed: list[FullSyncPhase] = []
        deletion_report: DeletionExecutionReport | None = None
        for phase in order:
            if is_stopping():
                return FullSyncRunReport(order, tuple(completed), stopped=True)
            try:
                if phase is FullSyncPhase.CATALOG_COPY:
                    await run_catalog_copy()
                elif phase is FullSyncPhase.PLAYLIST_WRITE:
                    await run_playlist_write()
                elif phase is FullSyncPhase.OMNI_DELETE:
                    executor = self._deletion() if callable(self._deletion) else self._deletion
                    deletion_report = await executor.execute(
                        plan.deletion_plan,
                        on_action=on_deletion_action,
                        is_stopping=is_stopping,
                        finalize_database=finalize_database,
                    )
                    if not deletion_report.ok:
                        return FullSyncRunReport(
                            order,
                            tuple(completed),
                            stopped=deletion_report.stopped,
                            error=FullSyncApplyError(
                                "the OmniDelete phase did not finish",
                                code="full_sync_delete_failed",
                                partial=deletion_report.stopped,
                            ),
                            deleted_tracks=deletion_report.deleted_tracks,
                        )
                elif phase is FullSyncPhase.DATABASE_CLEANUP:
                    await run_database_cleanup()
                completed.append(phase)
            except FullSyncApplyError as exc:
                return FullSyncRunReport(order, tuple(completed), error=exc)
            except Exception as exc:
                return FullSyncRunReport(
                    order,
                    tuple(completed),
                    error=FullSyncApplyError(
                        f"full-sync phase {phase.value!r} failed: {type(exc).__name__}: {exc}",
                        code=f"full_sync_{phase.value}_failed",
                    ),
                )
        return FullSyncRunReport(
            order,
            tuple(completed),
            deleted_tracks=0 if deletion_report is None else deletion_report.deleted_tracks,
        )


__all__ = ["FullSyncOrchestrator", "FullSyncRunReport", "PhaseCallback"]
