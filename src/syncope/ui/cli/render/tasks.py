"""Task journal rendering."""

from __future__ import annotations

import json
from typing import Any

from syncope.application.dto.serialization import event_to_dict, record_to_dict
from syncope.application.dto.tasks import (
    CatalogTaskProgress,
    CatalogTaskSummary,
    FullSyncTaskProgress,
    FullSyncTaskSummary,
    MatchingTaskProgress,
    MatchingTaskSummary,
    PlaylistSyncTaskProgress,
    PlaylistSyncTaskSummary,
    PlaylistTaskProgress,
    PlaylistTaskSummary,
    SyncTaskProgress,
    SyncTaskSummary,
    TaskEvent,
    TaskRecord,
    TaskState,
    escape_control,
)
from syncope.ui.cli.render.catalog import format_catalog_progress
from syncope.ui.cli.render.common import _ts, format_progress
from syncope.ui.cli.render.matching import format_matching_progress
from syncope.ui.cli.render.playlists import format_playlist_progress


def format_task_line(record: TaskRecord) -> str:
    """One history row."""
    summary = record.summary
    if isinstance(summary, MatchingTaskSummary):
        counters = (
            f"candidates={summary.candidate_pairs} accepted={summary.accepted} rejected={summary.rejected} "
            f"unmatched={summary.unmatched_local}/{summary.unmatched_remote}"
        )
    elif isinstance(summary, CatalogTaskSummary):
        counters = (
            f"scanned={summary.scanned} created={summary.created} updated={summary.updated} skipped={summary.skipped}"
        )
    elif isinstance(summary, PlaylistTaskSummary):
        counters = (
            f"scanned={summary.scanned} candidates={summary.candidates} created={summary.created} "
            f"updated={summary.updated} skipped={summary.skipped} "
            f"entries={summary.entries_resolved}/{summary.entries_resolved + summary.entries_skipped}"
        )
    elif isinstance(summary, SyncTaskSummary):
        counters = (
            f"actions={summary.actions_total} completed={summary.completed} failed={summary.failed} "
            f"uncertain={summary.uncertain} conflicts={summary.conflicts}"
        )
    elif isinstance(summary, PlaylistSyncTaskSummary):
        counters = (
            f"pairs={summary.pairs_done}/{summary.pairs_total} writes={summary.writes_done}/{summary.writes_total} "
            f"blocked_pairs={summary.blocked_pairs} duplicates={summary.duplicates_reported}"
        )
    elif isinstance(summary, FullSyncTaskSummary):
        counters = (
            f"actions={summary.completed}/{summary.actions_total} failed={summary.failed} "
            f"uncertain={summary.uncertain} partial={str(summary.partial).lower()} "
            f"deleted={summary.deleted_tracks}"
        )
    else:
        counters = (
            "-" if summary is None else f"files={summary.files} dirs={summary.directories} issues={summary.issues}"
        )
    complete = record.complete
    completeness = "-" if complete is None else ("partial" if not complete else "complete")
    return (
        f"{record.task_id.value}  {record.kind.value}  device={record.device_id.value}  "
        f"state={record.state.value}  {completeness}  {counters}  created={record.created_at.isoformat()}"
    )


def format_task(record: TaskRecord) -> str:
    """Detailed task view including bounded diagnostics."""
    lines = [format_task_line(record)]
    lines.append(f"version: {record.version}")
    lines.append(
        f"started: {_ts(record.started_at)}  finished: {_ts(record.finished_at)}  updated: {record.updated_at}"
    )
    if record.progress is not None:
        if isinstance(record.progress, MatchingTaskProgress):
            lines.append(
                "progress: " + format_matching_progress(record.task_id.value, record.progress).split("] ", 1)[-1]
            )
        elif isinstance(record.progress, PlaylistTaskProgress):
            lines.append(
                "progress: " + format_playlist_progress(record.task_id.value, record.progress).split("] ", 1)[-1]
            )
        elif isinstance(record.progress, CatalogTaskProgress):
            lines.append(
                "progress: " + format_catalog_progress(record.task_id.value, record.progress).split("] ", 1)[-1]
            )
        elif isinstance(record.progress, PlaylistSyncTaskProgress):
            lines.append(
                f"progress: pairs={record.progress.pairs_done}/{record.progress.pairs_total} "
                f"writes={record.progress.writes_done}/{record.progress.writes_total} "
                f"blocked_pairs={record.progress.blocked_pairs}"
            )
        elif isinstance(record.progress, SyncTaskProgress):
            lines.append(
                f"progress: actions={record.progress.actions_total} completed={record.progress.completed} "
                f"failed={record.progress.failed} uncertain={record.progress.uncertain} "
                f"conflicts={record.progress.conflicts}"
            )
        elif isinstance(record.progress, FullSyncTaskProgress):
            lines.append(
                f"progress: actions={record.progress.completed}/{record.progress.actions_total} "
                f"failed={record.progress.failed} uncertain={record.progress.uncertain} "
                f"purges={record.progress.purges_done} "
                f"playlist_deletes={record.progress.playlist_deletes_done} "
                f"unlinks={record.progress.unlinks_done}"
            )
        else:
            lines.append("progress: " + format_progress(record.task_id.value, record.progress).split("] ", 1)[-1])
    if record.summary is not None:
        summary = record.summary
        lines.append(f"duration_seconds: {summary.duration_seconds:.3f}")
        lines.append(f"dropped_diagnostics: {summary.dropped_diagnostics}")
        if isinstance(summary, PlaylistSyncTaskSummary):
            for sync_item in summary.diagnostics:
                location = "" if sync_item.device_id is None else f" {escape_control(sync_item.device_id)}"
                if sync_item.line is not None:
                    location = f"{location}:{sync_item.line}"
                lines.append(f"  issue [{sync_item.code}]{location}: {escape_control(sync_item.message)}")
        elif isinstance(summary, PlaylistTaskSummary):
            lines.append(f"enumeration_complete: {summary.enumeration_complete}")
            for playlist_item in summary.diagnostics:
                location = escape_control(playlist_item.path)
                if playlist_item.line is not None:
                    location = f"{location}:{playlist_item.line}"
                lines.append(f"  diagnostic [{playlist_item.code}] {location}: {escape_control(playlist_item.message)}")
        else:
            label = "diagnostic" if isinstance(summary, CatalogTaskSummary) else "issue"
            for item in summary.diagnostics:
                lines.append(f"  {label} [{item.kind}] {escape_control(item.path)}: {escape_control(item.message)}")
    if record.error is not None:
        lines.append(f"error [{record.error.code}]: {escape_control(record.error.message)}")
    if record.state is TaskState.INTERRUPTED:
        lines.append("the task was interrupted by executor loss; it was not cancelled by a user and was not retried")
    return "\n".join(lines)


def format_event(event: TaskEvent) -> str:
    """One durable event row."""
    payload = json.dumps(dict(event.payload), ensure_ascii=False, sort_keys=True)
    return f"{event.sequence}  {event.timestamp.isoformat()}  {event.event_type.value}  {escape_control(payload)}"


def task_json(record: TaskRecord) -> dict[str, Any]:
    """JSON payload of one task."""
    return record_to_dict(record)


def events_json(events: tuple[TaskEvent, ...]) -> dict[str, Any]:
    """JSON payload of the journal listing."""
    return {"events": [event_to_dict(event) for event in events]}


__all__ = ["events_json", "format_event", "format_task", "format_task_line", "task_json"]
