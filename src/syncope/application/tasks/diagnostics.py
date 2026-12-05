"""Scan summaries and typed error diagnostics (ADR-0026).

Diagnostics are bounded: the first 100 issues with escaped, length-limited
messages plus the number of dropped entries. Tracebacks and secrets are never
stored as user payloads.
"""

from __future__ import annotations

from syncope.application.catalog_sync.codec import unpromoted_delete_previews
from syncope.application.dto.catalog import CatalogScanOutcome
from syncope.application.dto.playlists import PlaylistScanOutcome
from syncope.application.dto.sync import SyncApplyOutcome, SyncPlanOutcome
from syncope.application.dto.tasks import (
    MAX_DIAGNOSTICS,
    MAX_ERROR_MESSAGE_LENGTH,
    MAX_MESSAGE_LENGTH,
    CatalogTaskSummary,
    MatchingTaskSummary,
    PlaylistTaskDiagnostic,
    PlaylistTaskSummary,
    SyncTaskSummary,
    TaskDiagnostic,
    TaskError,
    TaskProgress,
    TaskSummary,
    bounded_text,
)
from syncope.application.matching.errors import MatchingLimitExceededError
from syncope.application.matching.ports import MatchingOutcome
from syncope.domain.devices.scan import ScanResult
from syncope.domain.sync.models import FrozenSyncPlan


def build_summary(result: ScanResult, progress: TaskProgress, duration_seconds: float) -> TaskSummary:
    """Summarize a returned scan; the full entry list never enters the journal."""
    kept = result.issues[:MAX_DIAGNOSTICS]
    return TaskSummary(
        directories=progress.directories,
        files=len(result.entries),
        issues=len(result.issues),
        complete=result.complete,
        duration_seconds=max(duration_seconds, 0.0),
        diagnostics=tuple(
            TaskDiagnostic(
                path=bounded_text(issue.path, MAX_ERROR_MESSAGE_LENGTH),
                kind=issue.kind.value,
                message=bounded_text(issue.message, MAX_MESSAGE_LENGTH),
            )
            for issue in kept
        ),
        dropped_diagnostics=len(result.issues) - len(kept),
    )


def build_catalog_summary(outcome: CatalogScanOutcome, duration_seconds: float) -> CatalogTaskSummary:
    """Summarize a catalog run with bounded diagnostics and explicit completeness."""
    kept = outcome.diagnostics[:MAX_DIAGNOSTICS]
    return CatalogTaskSummary(
        scanned=outcome.scanned,
        eligible=outcome.eligible,
        processed=outcome.processed,
        created=outcome.created,
        updated=outcome.updated,
        skipped=outcome.skipped,
        metadata_errors=outcome.metadata_errors,
        hash_errors=outcome.hash_errors,
        complete=outcome.complete,
        duration_seconds=max(duration_seconds, 0.0),
        diagnostics=tuple(
            TaskDiagnostic(
                path=bounded_text(item.path, MAX_ERROR_MESSAGE_LENGTH),
                kind=item.kind.value,
                message=bounded_text(item.message, MAX_MESSAGE_LENGTH),
            )
            for item in kept
        ),
        dropped_diagnostics=outcome.dropped_diagnostics + len(outcome.diagnostics) - len(kept),
    )


def build_playlist_summary(outcome: PlaylistScanOutcome, duration_seconds: float) -> PlaylistTaskSummary:
    """Summarize a playlist run with bounded diagnostics and explicit completeness."""
    kept = outcome.diagnostics[:MAX_DIAGNOSTICS]
    return PlaylistTaskSummary(
        scanned=outcome.scanned,
        candidates=outcome.candidates,
        processed=outcome.processed,
        created=outcome.created,
        updated=outcome.updated,
        skipped=outcome.skipped,
        entries_resolved=outcome.entries_resolved,
        entries_skipped=outcome.entries_skipped,
        enumeration_complete=outcome.enumeration_complete,
        complete=outcome.complete,
        duration_seconds=max(duration_seconds, 0.0),
        diagnostics=tuple(
            PlaylistTaskDiagnostic(
                code=item.code.value,
                path=bounded_text(item.path, MAX_ERROR_MESSAGE_LENGTH),
                line=item.line,
                message=bounded_text(item.message, MAX_MESSAGE_LENGTH),
            )
            for item in kept
        ),
        dropped_diagnostics=outcome.dropped_diagnostics + len(outcome.diagnostics) - len(kept),
    )


def build_matching_summary(outcome: MatchingOutcome, duration_seconds: float) -> MatchingTaskSummary:
    """Summarize a completed matching run; the candidate graph is never journaled."""
    progress = outcome.progress
    return MatchingTaskSummary(
        local_loaded=progress.local_loaded,
        remote_loaded=progress.remote_loaded,
        rule_checks=progress.rule_checks,
        candidate_pairs=progress.candidate_pairs,
        accepted=progress.accepted,
        rejected=progress.rejected,
        unmatched_local=progress.unmatched_local,
        unmatched_remote=progress.unmatched_remote,
        complete=True,
        duration_seconds=max(duration_seconds, 0.0),
    )


def _preview_text(path: object) -> str:
    slot = getattr(path, "slot", "")
    value = getattr(path, "path", None)
    relative = "" if value is None else str(getattr(value, "value", value))
    return f"{slot}/{relative}" if slot else relative


def build_sync_plan_summary(
    outcome: SyncPlanOutcome,
    duration_seconds: float,
) -> SyncTaskSummary:
    """Dry-plan report; conflicts and previews are warnings, not silent success."""
    plan = outcome.plan
    previews = tuple(_preview_text(item.path) for item in unpromoted_delete_previews(plan))
    blocked = bool(plan.blockers)
    requires_new_plan = bool(plan.conflicts) or blocked or not plan.observations_complete
    return SyncTaskSummary(
        actions_total=plan.ledger_action_count,
        completed=0,
        failed=0,
        uncertain=0,
        copies_total=len(plan.actions),
        deletes_total=len(plan.delete_actions),
        conflicts=len(plan.conflicts),
        complete=not requires_new_plan and not previews,
        duration_seconds=max(duration_seconds, 0.0),
        plan_id=plan.plan_id,
        plan_fingerprint=plan.plan_fingerprint,
        delete_previews=previews,
        blocked=blocked,
        requires_new_plan=requires_new_plan,
    )


def build_sync_apply_summary(
    outcome: SyncApplyOutcome,
    plan: FrozenSyncPlan,
    duration_seconds: float,
) -> SyncTaskSummary:
    """Apply report; uncertain effects and previews are never a clean completion."""
    copies_total = len(plan.actions)
    deletes_total = len(plan.delete_actions)
    deletes_started = deletes_total > 0 and outcome.completed >= copies_total
    deletes_completed = max(0, min(outcome.completed - copies_total, deletes_total))
    deletes_failed = min(outcome.failed, deletes_total) if deletes_started else 0
    deletes_uncertain = min(outcome.uncertain, deletes_total) if deletes_started else 0
    return SyncTaskSummary(
        actions_total=plan.ledger_action_count,
        completed=outcome.completed,
        failed=outcome.failed,
        uncertain=outcome.uncertain,
        copies_total=copies_total,
        copies_completed=outcome.completed - deletes_completed,
        copies_failed=outcome.failed - deletes_failed,
        copies_uncertain=outcome.uncertain - deletes_uncertain,
        deletes_total=deletes_total,
        deletes_completed=deletes_completed,
        deletes_failed=deletes_failed,
        deletes_uncertain=deletes_uncertain,
        conflicts=len(plan.conflicts),
        complete=(
            outcome.error is None
            and outcome.failed == 0
            and outcome.uncertain == 0
            and not outcome.blocked
            and not outcome.requires_new_plan
            and (not outcome.delete_previews or deletes_total > 0)
        ),
        duration_seconds=max(duration_seconds, 0.0),
        plan_id=plan.plan_id,
        plan_fingerprint=plan.plan_fingerprint,
        delete_previews=outcome.delete_previews,
        blocked=outcome.blocked,
        requires_new_plan=outcome.requires_new_plan,
    )


def sync_error(exc: Exception) -> TaskError:
    """Stable sync failure codes without exposing tracebacks or secrets."""
    from syncope.application.errors import (
        SyncPlanConsumedError,
        SyncPlanNotFoundError,
        SyncPlanStorageError,
        SyncStepTransitionError,
    )

    if isinstance(exc, SyncPlanConsumedError):
        code = "sync_plan_consumed"
    elif isinstance(exc, SyncPlanNotFoundError):
        code = "sync_plan_not_found"
    elif isinstance(exc, SyncPlanStorageError):
        code = "sync_plan_invalid"
    elif isinstance(exc, SyncStepTransitionError):
        code = "sync_step_conflict"
    else:
        code = "sync_failed"
    return TaskError(code=code, message=bounded_text(f"{type(exc).__name__}: {exc}", MAX_ERROR_MESSAGE_LENGTH))


def transport_error(exc: Exception) -> TaskError:
    """Failure to obtain a transport (connection, capability, configuration)."""
    return TaskError(
        code="transport_unavailable",
        message=bounded_text(f"{type(exc).__name__}: {exc}", MAX_ERROR_MESSAGE_LENGTH),
    )


def scan_error(exc: Exception) -> TaskError:
    """Failure raised by the transport while scanning."""
    return TaskError(
        code="scan_failed",
        message=bounded_text(f"{type(exc).__name__}: {exc}", MAX_ERROR_MESSAGE_LENGTH),
    )


def catalog_error(exc: Exception) -> TaskError:
    """Failure raised while ingesting the catalog (transport, DB or programmer error)."""
    return TaskError(
        code="catalog_failed",
        message=bounded_text(f"{type(exc).__name__}: {exc}", MAX_ERROR_MESSAGE_LENGTH),
    )


def playlist_error(exc: Exception) -> TaskError:
    """Failure raised while importing playlists (transport, DB or programmer error)."""
    return TaskError(
        code="playlist_failed",
        message=bounded_text(f"{type(exc).__name__}: {exc}", MAX_ERROR_MESSAGE_LENGTH),
    )


def matching_error(exc: Exception) -> TaskError:
    """Failure raised while matching; limit violations have a stable code."""
    if isinstance(exc, MatchingLimitExceededError):
        return TaskError(
            code="matching_limit_exceeded",
            message=bounded_text(f"{type(exc).__name__}: {exc}", MAX_ERROR_MESSAGE_LENGTH),
        )
    return TaskError(
        code="matching_failed",
        message=bounded_text(f"{type(exc).__name__}: {exc}", MAX_ERROR_MESSAGE_LENGTH),
    )


def journal_error(exc: Exception) -> TaskError:
    """A durable write failed; the scan is stopped instead of reporting success."""
    return TaskError(
        code="journal_write_failed",
        message=bounded_text(f"{type(exc).__name__}: {exc}", MAX_ERROR_MESSAGE_LENGTH),
    )


def executor_lost_error() -> TaskError:
    """Reason recorded when recovery interrupts an unfinished task."""
    return TaskError(
        code="executor_lost",
        message="the previous executor stopped without finishing this task; it was not retried",
    )
