"""Playlist synchronization rendering."""

from __future__ import annotations

from syncope.application.dto.tasks import PlaylistSyncTaskSummary, TaskRecord, escape_control
from syncope.application.playlists.sync.models import FrozenPlaylistPlan, PlaylistSyncStepRecord


def format_playlist_sync_plan(plan: FrozenPlaylistPlan) -> str:
    """Human plan with pair modes, blockers, write targets and separate counters."""
    lines = [
        f"plan={plan.plan_id} pairs={len(plan.pairs)} writes={len(plan.writes)}",
    ]
    for pair in plan.pairs:
        leader = "-" if pair.leader_device_id is None else pair.leader_device_id.value
        state = "blocked" if pair.blocking else "clean"
        lines.append(
            f"pair {pair.pair_id} mode={pair.mode} leader={leader} "
            f"duplicates=left:{pair.left_duplicates},right:{pair.right_duplicates} {state}"
        )
        for issue in pair.issues:
            location = "" if issue.device_id is None else f" device={issue.device_id.value}"
            line = "" if issue.line is None else f" line={issue.line}"
            blocking = "blocking" if issue.blocking else "info"
            lines.append(f"  issue {issue.code} {blocking}{location}{line}")
        for duplicate in pair.duplicates:
            removed = "removed" if duplicate.removed else "kept"
            lines.append(
                f"  duplicate device={duplicate.device_id.value if duplicate.device_id else '-'} "
                f"kept={duplicate.kept_position} duplicate={duplicate.duplicate_position} "
                f"evidence={duplicate.evidence} {removed}"
            )
    for write in plan.writes:
        lines.append(
            f"write pair={write.pair_id} device={write.target.location.device_id.value} "
            f"path={escape_control(write.target.location.raw_path)} "
            f"entries={write.entries_before}->{write.entries_after} "
            f"merge_removed={write.merge_removed} duplicates_removed={write.duplicates_removed} "
            f"sha256={write.output_sha256}"
        )
    return "\n".join(lines)


def format_playlist_sync_apply(
    record: TaskRecord,
    plan: FrozenPlaylistPlan,
    steps: tuple[PlaylistSyncStepRecord, ...],
    summary: PlaylistSyncTaskSummary,
) -> str:
    """Human apply report with durable step states and rescan advice."""
    lines = [
        f"plan={plan.plan_id} task={record.task_id.value} state={record.state.value} "
        f"steps={len(steps)} done={sum(step.state.value == 'done' for step in steps)} "
        f"failed={sum(step.state.value == 'failed' for step in steps)} "
        f"uncertain={sum(step.state.value == 'uncertain' for step in steps)} "
        f"merge_removed={summary.merge_removed} duplicates_reported={summary.duplicates_reported} "
        f"duplicates_removed={summary.duplicates_removed}",
    ]
    writes = tuple(sorted(plan.writes, key=lambda write: (write.pair_id, write.target.location.device_id.value)))
    for index, step in enumerate(steps):
        write = writes[index] if index < len(writes) else None
        target = "" if write is None else f" device={write.target.location.device_id.value}"
        backup = "" if step.backup_sha256 is None else " backup=available"
        code = "" if step.code is None else f" code={step.code}"
        lines.append(f"  step {step.action_index} state={step.state.value}{target}{backup}{code}")
    pending_pairs = {
        writes[index].pair_id
        for index, step in enumerate(steps)
        if step.state.value == "pending" and index < len(writes)
    }
    for pair in plan.pairs:
        if pair.blocking or pair.pair_id in pending_pairs:
            reasons = ",".join(issue.code for issue in pair.issues) or "replace_unavailable"
            lines.append(f"blocked pair={pair.pair_id} reasons={reasons}")
    if record.error is not None:
        lines.append(f"error code={record.error.code} message={escape_control(record.error.message)}")
    if any(step.state.value == "done" for step in steps):
        devices = sorted(
            {
                writes[index].target.location.device_id.value
                for index, step in enumerate(steps)
                if step.state.value == "done" and index < len(writes)
            }
        )
        lines.append(f"rescan: playlists scan {' '.join(devices)}")
    return "\n".join(lines)


__all__ = ["format_playlist_sync_apply", "format_playlist_sync_plan"]
