"""Full-sync CLI commands (ADR-0033)."""

from __future__ import annotations

import argparse
import uuid

from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.tasks import FullSyncTaskSummary, TaskState
from syncope.application.errors import InvalidRequestError
from syncope.application.full_sync.models import FullSyncPlan
from syncope.application.settings.enums import ScopePolicy
from syncope.domain.devices.models import DeviceId
from syncope.ui.cli import render
from syncope.ui.cli.commands.common import open_runtime


def _has_deletion_targets(plan: FullSyncPlan) -> bool:
    deletion = plan.deletion_plan
    return bool(
        deletion.unlinks or deletion.catalog_delete_track_ids or deletion.playlist_purges or deletion.playlist_deletes
    )


def _full_sync_exit_code(record: object) -> int:
    state = getattr(record, "state", None)
    summary = getattr(record, "summary", None)
    if state is TaskState.CANCELLED:
        return render.EXIT_CANCELLED
    if state is not TaskState.SUCCEEDED:
        return render.EXIT_FAILURE
    if isinstance(summary, FullSyncTaskSummary) and (
        summary.partial or not summary.complete or summary.requires_new_plan
    ):
        return render.EXIT_PARTIAL
    return render.EXIT_OK


async def _full_sync_run(args: argparse.Namespace) -> int:
    left = DeviceId(args.left_device)
    right = DeviceId(args.right_device)
    if left == right:
        raise InvalidRequestError("full sync requires two different devices")
    plan_id = uuid.uuid4().hex
    async with open_runtime(
        config_path=args.config,
        execute=True,
        with_full_sync=True,
    ) as runtime:
        planner = runtime.full_sync_planner
        if planner is None:
            raise InvalidRequestError("full sync is unavailable in this runtime")
        scope_policy = (
            ScopePolicy(args.scope_policy) if args.scope_policy is not None else runtime.config.full_sync.scope_policy
        )

        async def build(left_entry: DeviceEntry, right_entry: DeviceEntry) -> FullSyncPlan:
            return await planner.plan(
                plan_id=plan_id,
                left=left_entry,
                right=right_entry,
                slot=args.slot,
                pair_id=args.pair,
                playlist_pair_id=args.playlist_pair,
                scope_policy=scope_policy,
                on_progress=lambda progress: None,
                is_stopping=lambda: False,
            )

        plan = await runtime.manager.preplan_full_sync(
            plan_id,
            left,
            right,
            build,
        )
        assert isinstance(plan, FullSyncPlan)
        if _has_deletion_targets(plan) and not args.confirm_deletes:
            runtime.manager.release_full_sync_preplan(plan.plan_id)
            preview = render.format_full_sync_plan(plan)
            raise InvalidRequestError(
                "sync_delete_confirmation_required: the deletion plan has targets; "
                "pass --confirm-deletes to execute it\n" + preview
            )
        record = await runtime.manager.submit_full_sync(plan, left, right)
        outcome = await runtime.manager.await_result(record.task_id)
    if args.json:
        print(render.dump_json(render.task_json(outcome.record)))
    else:
        print(render.format_full_sync_result(outcome.record))
    return _full_sync_exit_code(outcome.record)


__all__ = ["_full_sync_run"]
