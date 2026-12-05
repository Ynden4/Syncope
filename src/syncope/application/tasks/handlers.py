"""Per-kind terminal result handlers for the task journal."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any

from syncope.application.dto.catalog import CatalogScanOutcome
from syncope.application.dto.full_sync import FullSyncRunOutcome
from syncope.application.dto.playlists import PlaylistScanOutcome
from syncope.application.dto.sync import SyncApplyOutcome, SyncPlanOutcome
from syncope.application.dto.tasks import (
    MatchingTaskProgress,
    PlaylistSyncDiagnostic,
    PlaylistSyncTaskProgress,
    PlaylistSyncTaskSummary,
    PlaylistTaskProgress,
    SyncTaskProgress,
    TaskError,
    TaskEventDraft,
    TaskEventType,
    TaskProgress,
    TaskState,
)
from syncope.application.errors import TaskJournalError
from syncope.application.matching.ports import MatchingOutcome
from syncope.application.playlists.sync.executor import ApplyReport
from syncope.application.playlists.sync.models import FrozenPlaylistPlan, PlaylistSyncStepState
from syncope.application.playlists.sync.ports import (
    PlaylistDiscoveryOutcome,
    PlaylistSyncApplyOutcome,
    PlaylistSyncPlanOutcome,
)
from syncope.application.tasks.diagnostics import (
    build_catalog_summary,
    build_matching_summary,
    build_playlist_summary,
    build_summary,
    build_sync_apply_summary,
    build_sync_plan_summary,
)
from syncope.application.tasks.execution import TaskExecution, TaskOutcome, TaskResult
from syncope.application.tasks.ports import TaskUnitOfWorkProtocol
from syncope.domain.devices.scan import ScanResult


class ResultHandlers:
    """Write the final record/event and the kind-specific summary for one result."""

    async def persist(
        self,
        uow: TaskUnitOfWorkProtocol,
        *,
        execution: TaskExecution,
        current: Any,
        succeeded: bool,
        result: TaskResult,
        failure: TaskError | None,
        now: datetime,
    ) -> TaskOutcome:
        journal = uow.tasks
        if succeeded and isinstance(result, FullSyncRunOutcome):
            updated = replace(current.succeed(now, result.summary), progress=result.progress)
            await journal.transition(
                updated,
                expected_state=current.state,
                expected_version=current.version,
                event=TaskEventDraft(
                    event_type=TaskEventType.SUCCEEDED,
                    timestamp=now,
                    payload={
                        "plan_id": result.plan_id,
                        "actions_total": result.summary.actions_total,
                        "completed": result.summary.completed,
                        "partial": result.summary.partial,
                        "deleted_tracks": result.summary.deleted_tracks,
                        "complete": result.summary.complete,
                    },
                ),
            )
            return TaskOutcome(record=updated, result=result)
        if isinstance(result, PlaylistSyncPlanOutcome):
            duration = (now - (current.started_at or current.created_at)).total_seconds()
            plan = result.plan
            playlist_progress = (
                execution.latest
                if isinstance(execution.latest, PlaylistSyncTaskProgress)
                else PlaylistSyncTaskProgress(
                    pairs_total=len(plan.pairs),
                    pairs_done=len(plan.pairs),
                    writes_total=len(plan.writes),
                )
            )
            playlist_summary = self._playlist_plan_summary(plan, duration, playlist_progress)
            updated = replace(current.succeed(now, playlist_summary), progress=playlist_progress)
            await uow.playlist_sync.save(current.task_id, plan)
            await journal.transition(
                updated,
                expected_state=current.state,
                expected_version=current.version,
                event=TaskEventDraft(
                    event_type=TaskEventType.SUCCEEDED,
                    timestamp=now,
                    payload={
                        "plan_id": plan.plan_id,
                        "pairs": playlist_summary.pairs_total,
                        "writes": playlist_summary.writes_total,
                        "blocked_pairs": playlist_summary.blocked_pairs,
                        "duplicates": playlist_summary.duplicates_reported,
                        "complete": playlist_summary.complete,
                    },
                ),
            )
            return TaskOutcome(record=updated, result=result)
        if isinstance(result, PlaylistDiscoveryOutcome):
            duration = (now - (current.started_at or current.created_at)).total_seconds()
            report = result.report
            pairs = len(report.proposals)
            blocked = sum(1 for proposal in report.proposals if proposal.status in ("ambiguous", "unverified"))
            discovery_summary = PlaylistSyncTaskSummary(
                pairs_total=pairs,
                pairs_done=pairs,
                writes_total=0,
                writes_done=0,
                blocked_pairs=blocked,
                duplicates_reported=0,
                duplicates_removed=0,
                merge_removed=0,
                complete=report.complete,
                duration_seconds=duration,
                blocked=blocked > 0,
            )
            discovery_progress = (
                execution.latest
                if isinstance(execution.latest, PlaylistSyncTaskProgress)
                else PlaylistSyncTaskProgress(pairs_total=pairs, pairs_done=pairs, blocked_pairs=blocked)
            )
            updated = replace(current.succeed(now, discovery_summary), progress=discovery_progress)
            await uow.playlist_discovery.save_discovery_report(current.task_id, report)
            await journal.transition(
                updated,
                expected_state=current.state,
                expected_version=current.version,
                event=TaskEventDraft(
                    event_type=TaskEventType.SUCCEEDED,
                    timestamp=now,
                    payload={
                        "pairs": pairs,
                        "blocked": blocked,
                        "saved": report.saved_count,
                        "complete": report.complete,
                    },
                ),
            )
            return TaskOutcome(record=updated, result=result)
        if isinstance(result, PlaylistSyncApplyOutcome):
            playlist_plan = execution.playlist_plan
            if playlist_plan is None:
                raise TaskJournalError("playlist apply outcome has no sealed plan")
            plan = playlist_plan
            duration = (now - (current.started_at or current.created_at)).total_seconds()
            apply_progress = (
                execution.latest
                if isinstance(execution.latest, PlaylistSyncTaskProgress)
                else PlaylistSyncTaskProgress(
                    pairs_total=len(plan.pairs),
                    writes_total=len(plan.writes),
                )
            )
            apply_summary = self._playlist_apply_summary(plan, result.report, duration, apply_progress)
            if failure is None:
                updated = replace(current.succeed(now, apply_summary), progress=apply_progress)
                apply_event = TaskEventType.SUCCEEDED
            else:
                updated = replace(current.fail(now, failure), progress=apply_progress, summary=apply_summary)
                apply_event = TaskEventType.FAILED
            await journal.transition(
                updated,
                expected_state=current.state,
                expected_version=current.version,
                event=TaskEventDraft(
                    event_type=apply_event,
                    timestamp=now,
                    payload={
                        "plan_id": plan.plan_id,
                        "writes": apply_summary.writes_total,
                        "done": apply_summary.writes_done,
                        "failed": apply_summary.failed,
                        "uncertain": apply_summary.uncertain,
                        "complete": apply_summary.complete,
                        "requires_new_plan": apply_summary.requires_new_plan,
                    },
                ),
            )
            return TaskOutcome(record=updated, result=result)
        if isinstance(result, SyncPlanOutcome):
            duration = (now - (current.started_at or current.created_at)).total_seconds()
            summary = build_sync_plan_summary(result, duration)
            progress = (
                execution.latest
                if isinstance(execution.latest, SyncTaskProgress)
                else SyncTaskProgress(actions_total=result.plan.ledger_action_count)
            )
            updated = replace(current.succeed(now, summary), progress=progress)
            await uow.sync.save(current.task_id, result.plan)
            await journal.transition(
                updated,
                expected_state=current.state,
                expected_version=current.version,
                event=TaskEventDraft(
                    event_type=TaskEventType.SUCCEEDED,
                    timestamp=now,
                    payload={
                        "plan_id": result.plan.plan_id,
                        "plan_fingerprint": result.plan.plan_fingerprint,
                        "actions_total": summary.actions_total,
                        "conflicts": summary.conflicts,
                        "complete": summary.complete,
                        "apply_available": result.apply_available,
                    },
                ),
            )
            return TaskOutcome(record=updated, result=result)
        if isinstance(result, SyncApplyOutcome):
            sync_plan = execution.sync.plan if execution.sync is not None else None
            if sync_plan is None:
                raise TaskJournalError("sync apply outcome has no stored plan")
            duration = (now - (current.started_at or current.created_at)).total_seconds()
            sync_summary = build_sync_apply_summary(result, sync_plan, duration)
            sync_progress = (
                execution.latest
                if isinstance(execution.latest, SyncTaskProgress)
                else SyncTaskProgress(actions_total=sync_plan.ledger_action_count)
            )
            if result.error is None:
                updated = replace(current.succeed(now, sync_summary), progress=sync_progress)
                event_type = TaskEventType.SUCCEEDED
                apply_payload = {
                    "plan_id": sync_plan.plan_id,
                    "completed": sync_summary.completed,
                    "failed": sync_summary.failed,
                    "uncertain": sync_summary.uncertain,
                    "complete": sync_summary.complete,
                    "requires_new_plan": sync_summary.requires_new_plan,
                    **(
                        {
                            "actions_total": sync_summary.actions_total,
                            "copies_completed": sync_summary.copies_completed,
                            "deletes_total": sync_summary.deletes_total,
                            "deletes_completed": sync_summary.deletes_completed,
                            "deletes_failed": sync_summary.deletes_failed,
                            "deletes_uncertain": sync_summary.deletes_uncertain,
                        }
                        if sync_summary.deletes_total
                        else {}
                    ),
                }
            else:
                updated = replace(current.fail(now, result.error), progress=sync_progress, summary=sync_summary)
                event_type = TaskEventType.FAILED
                apply_payload = {
                    "code": result.error.code,
                    "message": result.error.message,
                    "plan_id": sync_plan.plan_id,
                    "uncertain": result.uncertain,
                    "requires_new_plan": result.requires_new_plan,
                    **(
                        {
                            "actions_total": sync_summary.actions_total,
                            "copies_completed": sync_summary.copies_completed,
                            "deletes_total": sync_summary.deletes_total,
                            "deletes_completed": sync_summary.deletes_completed,
                            "deletes_failed": sync_summary.deletes_failed,
                            "deletes_uncertain": sync_summary.deletes_uncertain,
                        }
                        if sync_summary.deletes_total
                        else {}
                    ),
                }
            await journal.transition(
                updated,
                expected_state=current.state,
                expected_version=current.version,
                event=TaskEventDraft(event_type=event_type, timestamp=now, payload=apply_payload),
            )
            return TaskOutcome(record=updated, result=result)
        outcome_result: TaskResult = None
        if succeeded and result is not None:
            started_at = current.started_at or current.created_at
            duration = (now - started_at).total_seconds()
            if isinstance(result, MatchingOutcome):
                matching_summary = build_matching_summary(result, duration)
                matching_latest = (
                    execution.latest if isinstance(execution.latest, MatchingTaskProgress) else result.progress
                )
                updated = replace(current.succeed(now, matching_summary), progress=matching_latest)
                event_type = TaskEventType.SUCCEEDED
                payload: dict[str, Any] = {
                    "local_loaded": matching_summary.local_loaded,
                    "remote_loaded": matching_summary.remote_loaded,
                    "rule_checks": matching_summary.rule_checks,
                    "candidate_pairs": matching_summary.candidate_pairs,
                    "accepted": matching_summary.accepted,
                    "rejected": matching_summary.rejected,
                    "unmatched_local": matching_summary.unmatched_local,
                    "unmatched_remote": matching_summary.unmatched_remote,
                    "complete": matching_summary.complete,
                }
            elif isinstance(result, CatalogScanOutcome):
                catalog_summary = build_catalog_summary(result, duration)
                updated = replace(current.succeed(now, catalog_summary), progress=execution.latest)
                event_type = TaskEventType.SUCCEEDED
                payload = {
                    "scanned": catalog_summary.scanned,
                    "eligible": catalog_summary.eligible,
                    "processed": catalog_summary.processed,
                    "created": catalog_summary.created,
                    "updated": catalog_summary.updated,
                    "skipped": catalog_summary.skipped,
                    "metadata_errors": catalog_summary.metadata_errors,
                    "hash_errors": catalog_summary.hash_errors,
                    "complete": catalog_summary.complete,
                }
            elif isinstance(result, PlaylistScanOutcome):
                playlist_scan_summary = build_playlist_summary(result, duration)
                playlist_scan_latest = (
                    execution.latest if isinstance(execution.latest, PlaylistTaskProgress) else PlaylistTaskProgress()
                )
                updated = replace(current.succeed(now, playlist_scan_summary), progress=playlist_scan_latest)
                event_type = TaskEventType.SUCCEEDED
                payload = {
                    "scanned": playlist_scan_summary.scanned,
                    "candidates": playlist_scan_summary.candidates,
                    "processed": playlist_scan_summary.processed,
                    "created": playlist_scan_summary.created,
                    "updated": playlist_scan_summary.updated,
                    "skipped": playlist_scan_summary.skipped,
                    "entries_resolved": playlist_scan_summary.entries_resolved,
                    "entries_skipped": playlist_scan_summary.entries_skipped,
                    "complete": playlist_scan_summary.complete,
                }
            else:
                if not isinstance(execution.latest, TaskProgress):
                    raise TaskJournalError("a device scan produced catalog progress")
                assert isinstance(result, ScanResult)
                scan_summary = build_summary(result, execution.latest, duration)
                final_progress = execution.latest.merged(
                    TaskProgress(files=len(result.entries), issues=len(result.issues))
                )
                updated = replace(current.succeed(now, scan_summary), progress=final_progress)
                event_type = TaskEventType.SUCCEEDED
                payload = {
                    "files": scan_summary.files,
                    "issues": scan_summary.issues,
                    "complete": scan_summary.complete,
                }
            outcome_result = result
        elif failure is not None and current.state is TaskState.RUNNING:
            updated = replace(current.fail(now, failure), progress=execution.latest)
            event_type = TaskEventType.FAILED
            payload = {"code": failure.code, "message": failure.message}
        else:
            updated = replace(current.cancel(now), progress=execution.latest)
            event_type = TaskEventType.CANCELLED
            payload = {"reason": "requested" if execution.cancel_requested else "shutdown"}
        await journal.transition(
            updated,
            expected_state=current.state,
            expected_version=current.version,
            event=TaskEventDraft(event_type=event_type, timestamp=now, payload=payload),
        )
        return TaskOutcome(record=updated, result=outcome_result)

    @staticmethod
    def _playlist_diagnostics(plan: FrozenPlaylistPlan) -> tuple[PlaylistSyncDiagnostic, ...]:
        diagnostics: list[PlaylistSyncDiagnostic] = []
        for pair in plan.pairs:
            for issue in pair.issues:
                diagnostics.append(
                    PlaylistSyncDiagnostic(
                        code=issue.code,
                        device_id=None if issue.device_id is None else issue.device_id.value,
                        line=issue.line,
                        message=issue.code,
                    )
                )
        return tuple(diagnostics)

    @classmethod
    def _playlist_plan_summary(
        cls,
        plan: FrozenPlaylistPlan,
        duration: float,
        progress: PlaylistSyncTaskProgress,
    ) -> PlaylistSyncTaskSummary:
        blocked = sum(1 for pair in plan.pairs if pair.blocking)
        duplicates = sum(len(pair.duplicates) for pair in plan.pairs)
        removed = sum(1 for pair in plan.pairs for item in pair.duplicates if item.removed)
        merge_removed = sum(write.merge_removed for write in plan.writes)
        return PlaylistSyncTaskSummary(
            pairs_total=len(plan.pairs),
            pairs_done=len(plan.pairs),
            writes_total=len(plan.writes),
            writes_done=0,
            blocked_pairs=blocked,
            duplicates_reported=duplicates,
            duplicates_removed=removed,
            merge_removed=merge_removed,
            complete=True,
            duration_seconds=duration,
            blocked=blocked > 0,
            diagnostics=cls._playlist_diagnostics(plan),
        )

    @classmethod
    def _playlist_apply_summary(
        cls,
        plan: FrozenPlaylistPlan,
        report: ApplyReport,
        duration: float,
        progress: PlaylistSyncTaskProgress,
    ) -> PlaylistSyncTaskSummary:
        done = sum(1 for outcome in report.outcomes if outcome.state.value == "done")
        writes = tuple(sorted(plan.writes, key=lambda write: (write.pair_id, write.target.location.device_id.value)))
        pending_pairs = {
            writes[outcome.action_index].pair_id
            for outcome in report.outcomes
            if outcome.state is PlaylistSyncStepState.PENDING and outcome.action_index < len(writes)
        }
        blocked = len({pair.pair_id for pair in plan.pairs if pair.blocking} | pending_pairs)
        duplicates = sum(len(pair.duplicates) for pair in plan.pairs)
        removed = sum(1 for pair in plan.pairs for item in pair.duplicates if item.removed)
        return PlaylistSyncTaskSummary(
            pairs_total=len(plan.pairs),
            pairs_done=len(plan.pairs),
            writes_total=len(plan.writes),
            writes_done=done,
            blocked_pairs=blocked,
            duplicates_reported=duplicates,
            duplicates_removed=removed,
            merge_removed=sum(write.merge_removed for write in plan.writes),
            complete=report.complete and blocked == 0,
            duration_seconds=duration,
            blocked=blocked > 0,
            requires_new_plan=report.requires_new_plan,
            failed=report.failed,
            uncertain=report.uncertain,
            diagnostics=cls._playlist_diagnostics(plan),
        )


__all__ = ["ResultHandlers"]
