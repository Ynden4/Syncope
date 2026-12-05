"""Audio synchronization rendering."""

from __future__ import annotations

from syncope.application.catalog_sync.codec import unpromoted_delete_previews
from syncope.application.catalog_sync.ports import StoredSyncPlan, SyncStepRecord, SyncStepState
from syncope.application.dto.tasks import SyncTaskProgress, SyncTaskSummary, TaskRecord, escape_control
from syncope.domain.sync.models import FrozenSyncPlan


def format_sync_progress(task_id: str, progress: SyncTaskProgress) -> str:
    """Physical action counters; no invented percentage."""
    text = (
        f"[{task_id}] sync actions={progress.actions_total} completed={progress.completed} "
        f"failed={progress.failed} uncertain={progress.uncertain} conflicts={progress.conflicts}"
    )
    if progress.deletes_total:
        text += f" deletes={progress.deletes_completed}/{progress.deletes_total}"
    return text


def _sync_scope(plan: FrozenSyncPlan) -> str:
    if plan.scope.pair_id is not None:
        return f"pair={plan.scope.pair_id}"
    if plan.scope.slot is not None:
        return f"slot={plan.scope.slot}"
    return "all"


def format_sync_plan(record: TaskRecord, plan: FrozenSyncPlan, *, apply_available: bool) -> str:
    """Human dry-plan report including warnings, blockers and previews."""
    lines = [
        f"plan={plan.plan_id} task={record.task_id.value} topology={plan.topology.value} "
        f"leader={None if plan.leader_device_id is None else plan.leader_device_id.value} "
        f"structure={plan.structure_mode.value} scope={_sync_scope(plan)} apply_available={str(apply_available).lower()}",
        f"actions={plan.ledger_action_count} conflicts={len(plan.conflicts)} metadata_match={plan.counts.metadata_match} "
        f"content_match={plan.counts.content_match} complete={str(plan.observations_complete).lower()}",
    ]
    for slot_scope in plan.scope.pair_slots:
        left_roots = ", ".join(escape_control(root.raw) for root in slot_scope.left_roots) or "-"
        right_roots = ", ".join(escape_control(root.raw) for root in slot_scope.right_roots) or "-"
        left_target = "-" if slot_scope.left_target is None else escape_control(slot_scope.left_target.raw)
        right_target = "-" if slot_scope.right_target is None else escape_control(slot_scope.right_target.raw)
        lines.append(
            f"scope slot={slot_scope.slot} left_roots=[{left_roots}] right_roots=[{right_roots}] "
            f"left_target={left_target} right_target={right_target}"
        )
    for action in plan.actions:
        target = "-" if action.target is None else action.target.raw_path
        lines.append(f"copy {action.path.slot}/{action.path.path.value} -> {target}")
    for conflict in plan.conflicts:
        left = ", ".join(escape_control(item.location.raw_path) for item in conflict.left_evidence) or "-"
        right = ", ".join(escape_control(item.location.raw_path) for item in conflict.right_evidence) or "-"
        lines.append(
            f"conflict {conflict.path.slot}/{conflict.path.path.value} reason={conflict.reason} "
            f"resolution={conflict.resolution} left=[{left}] right=[{right}]"
        )
    for index, delete in enumerate(plan.delete_actions, start=len(plan.actions)):
        target = delete.target.location.raw_path
        lines.append(
            f"delete {index}: {delete.path.slot}/{delete.path.path.value} -> "
            f"{escape_control(target)} proof={delete.proof} leader={delete.leader_device_id.value}"
        )
    for preview in unpromoted_delete_previews(plan):
        lines.append(f"would delete {preview.path.slot}/{preview.path.path.value} (not executed)")
    for blocker in plan.blockers:
        slot = "" if blocker.slot is None else f" slot={blocker.slot}"
        lines.append(f"blocked code={blocker.code}{slot}")
    for issue in plan.issues:
        path = "" if issue.path is None else f" path={escape_control(issue.path)}"
        lines.append(f"issue device={issue.device_id.value} code={issue.code}{path}")
    return "\n".join(lines)


def format_sync_apply(record: TaskRecord, summary: SyncTaskSummary) -> str:
    """Human apply report; deletion previews are explicitly not executed."""
    line = (
        f"plan={summary.plan_id or '-'} task={record.task_id.value} state={record.state.value} "
        f"completed={summary.completed} failed={summary.failed} uncertain={summary.uncertain} "
        f"pending={max(summary.actions_total - summary.completed - summary.failed - summary.uncertain, 0)} "
        f"requires_new_plan={str(summary.requires_new_plan).lower()} blocked={str(summary.blocked).lower()}"
    )
    if summary.deletes_total:
        line += f" copies={summary.copies_completed}/{summary.copies_total} deletes={summary.deletes_completed}/{summary.deletes_total}"
    lines = [line]
    for preview in summary.delete_previews:
        lines.append(f"would delete {escape_control(preview)} (not executed)")
    if record.error is not None:
        lines.append(f"error code={record.error.code} message={escape_control(record.error.message)}")
    return "\n".join(lines)


def format_sync_inspect(stored: StoredSyncPlan, steps: tuple[SyncStepRecord, ...]) -> str:
    """Read-only status of a stored plan and its durable steps."""
    plan = stored.plan
    done = sum(step.state is SyncStepState.DONE for step in steps)
    failed = sum(step.state is SyncStepState.FAILED for step in steps)
    uncertain = sum(step.state is SyncStepState.UNCERTAIN for step in steps)
    running = sum(step.state is SyncStepState.RUNNING for step in steps)
    pending = sum(step.state is SyncStepState.PENDING for step in steps)
    lines = [
        f"plan={plan.plan_id} plan_task={stored.plan_task_id.value} "
        f"apply_task={'-' if stored.apply_task_id is None else stored.apply_task_id.value} "
        f"actions={len(steps)} done={done} failed={failed} uncertain={uncertain} running={running} pending={pending}",
    ]
    for step in steps:
        code = "" if step.code is None else f" code={step.code}"
        observation = "" if step.observation is None else f" observation={step.observation.value}"
        if plan.algorithm_version == 2:
            lines.append(f"step {step.action_index} state={step.state.value}{code}{observation}")
            continue
        if step.action_index < len(plan.actions):
            action = plan.actions[step.action_index]
            label = f"{action.path.slot}/{action.path.path.value}"
        else:
            delete = plan.delete_actions[step.action_index - len(plan.actions)]
            label = f"delete {delete.path.slot}/{delete.path.path.value} proof={delete.proof}"
        lines.append(f"step {step.action_index} {label} state={step.state.value}{code}{observation}")
    for preview in unpromoted_delete_previews(plan):
        lines.append(f"would delete {preview.path.slot}/{preview.path.path.value} (not executed)")
    return "\n".join(lines)


__all__ = [
    "_sync_scope",
    "format_sync_apply",
    "format_sync_inspect",
    "format_sync_plan",
    "format_sync_progress",
]
