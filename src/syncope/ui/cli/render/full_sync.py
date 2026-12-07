"""Full-sync plan preview and terminal rendering (ADR-0033)."""

from __future__ import annotations

from syncope.application.dto.tasks import FullSyncTaskSummary, TaskRecord, escape_control
from syncope.application.full_sync.models import FullSyncPlan


def format_full_sync_plan(plan: FullSyncPlan) -> str:
    """Human preview of every phase and every destructive target."""
    deletion = plan.deletion_plan
    lines = [
        f"plan={plan.plan_id} topology={plan.topology.value} scope_policy={plan.scope_policy.value} "
        f"left={plan.left_device_id.value} right={plan.right_device_id.value}",
        f"catalog_actions={len(plan.catalog_plan.actions)} playlist_writes={len(plan.playlist_plan.writes)} "
        f"purges={len(deletion.playlist_purges)} playlist_deletes={len(deletion.playlist_deletes)} "
        f"unlinks={len(deletion.unlinks)} "
        f"catalog_deletes={len(deletion.catalog_delete_track_ids)} "
        f"merged_tracks={len(deletion.merged_track_ids)} "
        f"preserved={len(deletion.preserved_tracks)} partial={str(deletion.partial).lower()}",
    ]
    for write in plan.playlist_plan.writes:
        lines.append(
            f"playlist {write.kind.value} {escape_control(write.target.location.raw_path)} pair={write.pair_id}"
        )
    for guard in deletion.playlist_purges:
        lines.append(
            f"purge {escape_control(guard.original.location.raw_path)} removed_lines={len(guard.removed_lines)}"
        )
    for deletion_item in deletion.playlist_deletes:
        lines.append(
            f"delete-playlist {escape_control(deletion_item.target.location.raw_path)} "
            f"pair={escape_control(deletion_item.pair_id)} "
            f"cleanup_only={str(deletion_item.cleanup_only).lower()}"
        )
    for unlink in deletion.unlinks:
        lines.append(f"unlink {unlink.track_id.value} {escape_control(unlink.target.location.raw_path)}")
    for track_id in deletion.catalog_delete_track_ids:
        lines.append(f"delete-track {track_id.value}")
    for track_id in deletion.merged_track_ids:
        lines.append(f"merge-track {track_id.value}")
    for warning in deletion.warnings:
        location = ""
        if warning.device_id is not None:
            location = f" device={warning.device_id.value}"
        if warning.path is not None:
            location += f" path={escape_control(warning.path)}"
        lines.append(
            f"warning code={warning.code} severity={warning.severity.value}{location} "
            f"message={escape_control(warning.message)}"
        )
    return "\n".join(lines)


def format_full_sync_result(record: TaskRecord) -> str:
    """Terminal counters and bounded warnings of one full-sync task."""
    summary = record.summary
    if not isinstance(summary, FullSyncTaskSummary):
        return f"task={record.task_id.value} state={record.state.value}"
    lines = [
        f"plan={summary.plan_id or '-'} task={record.task_id.value} state={record.state.value} "
        f"actions={summary.completed}/{summary.actions_total} failed={summary.failed} "
        f"uncertain={summary.uncertain} partial={str(summary.partial).lower()} "
        f"complete={str(summary.complete).lower()} duration={summary.duration_seconds:.3f}s",
        f"catalog_copies={summary.catalog_copies_done} playlist_writes={summary.playlist_writes_done} "
        f"purges={summary.purges_done} playlist_deletes={summary.playlist_deletes_done} "
        f"unlinks={summary.unlinks_done} "
        f"deleted_tracks={summary.deleted_tracks} merged_tracks={summary.merged_tracks} "
        f"preserved_tracks={summary.preserved_tracks}",
    ]
    for warning in summary.warnings:
        lines.append(
            f"warning code={escape_control(warning.code)} severity={warning.severity} "
            f"message={escape_control(warning.message)}"
        )
    if record.error is not None:
        lines.append(f"error code={record.error.code} message={escape_control(record.error.message)}")
    return "\n".join(lines)


def full_sync_plan_json(plan: FullSyncPlan) -> dict[str, object]:
    """Machine-readable plan preview without the embedded raw artifacts."""
    deletion = plan.deletion_plan
    return {
        "plan_id": plan.plan_id,
        "topology": plan.topology.value,
        "scope_policy": plan.scope_policy.value,
        "left_device_id": plan.left_device_id.value,
        "right_device_id": plan.right_device_id.value,
        "catalog_actions": len(plan.catalog_plan.actions),
        "playlist_writes": len(plan.playlist_plan.writes),
        "purges": [guard.original.location.raw_path for guard in deletion.playlist_purges],
        "playlist_deletes": [
            {
                "pair_id": deletion_item.pair_id,
                "path": deletion_item.target.location.raw_path,
                "cleanup_only": deletion_item.cleanup_only,
            }
            for deletion_item in deletion.playlist_deletes
        ],
        "unlinks": [
            {"track_id": unlink.track_id.value, "path": unlink.target.location.raw_path} for unlink in deletion.unlinks
        ],
        "catalog_delete_track_ids": [track_id.value for track_id in deletion.catalog_delete_track_ids],
        "merged_track_ids": [track_id.value for track_id in deletion.merged_track_ids],
        "preserved_tracks": [
            {"track_id": track.track_id.value, "reason": track.reason.value} for track in deletion.preserved_tracks
        ],
        "warnings": [
            {
                "code": warning.code,
                "severity": warning.severity.value,
                "message": warning.message,
                "track_id": None if warning.track_id is None else warning.track_id.value,
                "device_id": None if warning.device_id is None else warning.device_id.value,
                "path": warning.path,
            }
            for warning in deletion.warnings
        ],
        "partial": deletion.partial,
    }


__all__ = ["format_full_sync_plan", "format_full_sync_result", "full_sync_plan_json"]
