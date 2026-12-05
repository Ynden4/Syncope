"""Audio synchronization commands."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Awaitable, Callable

from syncope.application.catalog_sync.codec import encode_plan, unpromoted_delete_previews
from syncope.application.catalog_sync.ports import StoredSyncPlan
from syncope.application.dto.sync import SyncPlanOutcome
from syncope.application.dto.tasks import SyncTaskProgress, SyncTaskSummary, TaskState, escape_control
from syncope.application.errors import InvalidRequestError
from syncope.domain.devices.models import DeviceId
from syncope.ui.cli import render
from syncope.ui.cli.commands.common import PRESENTER_INTERVAL, _plan_id_argument, open_runtime


def _sync_presenter(task_id: str, last_print: list[float]) -> Callable[[object], Awaitable[None]]:
    async def present(progress: object) -> None:
        if not isinstance(progress, SyncTaskProgress):
            return
        now = asyncio.get_running_loop().time()
        if now - last_print[0] < PRESENTER_INTERVAL:
            return
        last_print[0] = now
        print(render.format_sync_progress(task_id, progress), file=sys.stderr, flush=True)

    return present


async def _sync_plan(args: argparse.Namespace) -> int:
    last_print = [0.0]
    async with open_runtime(config_path=args.config, execute=True) as runtime:
        if runtime.sync is None:
            raise InvalidRequestError("sync planning requires configured devices")
        record = await runtime.manager.submit_sync_plan(
            DeviceId(args.left_device),
            DeviceId(args.right_device),
            slot=args.slot,
            pair_id=args.pair,
            include_deletes=args.include_deletes,
            on_progress=_sync_presenter("", last_print),
        )
        outcome = await runtime.manager.await_result(record.task_id)
    result = outcome.result
    if outcome.record.state is not TaskState.SUCCEEDED or not isinstance(result, SyncPlanOutcome):
        if args.json:
            error = outcome.record.error
            print(
                render.dump_json(
                    {
                        "task_id": outcome.record.task_id.value,
                        "state": outcome.record.state.value,
                        "error": None
                        if error is None
                        else {"code": error.code, "message": escape_control(error.message)},
                    }
                )
            )
        else:
            print(render.format_task(outcome.record))
        return render.scan_exit_code(outcome.record)
    plan = result.plan
    if args.json:
        print(
            render.dump_json(
                {
                    "task_id": outcome.record.task_id.value,
                    "plan": json.loads(encode_plan(plan)),
                    "apply_available": result.apply_available,
                }
            )
        )
    else:
        print(render.format_sync_plan(outcome.record, plan, apply_available=result.apply_available))
    if plan.conflicts or plan.blockers or plan.delete_previews or not plan.observations_complete:
        return render.EXIT_PARTIAL
    return render.EXIT_OK


async def _sync_apply(args: argparse.Namespace) -> int:
    plan_id = _plan_id_argument(args)
    last_print = [0.0]
    async with open_runtime(config_path=args.config, execute=True) as runtime:
        if runtime.sync is None:
            raise InvalidRequestError("sync apply requires configured devices")
        record = await runtime.manager.submit_sync_apply(
            plan_id,
            confirm_deletes=args.confirm_deletes,
            on_progress=_sync_presenter("", last_print),
        )
        outcome = await runtime.manager.await_result(record.task_id)
    if outcome.record.state is TaskState.CANCELLED:
        if args.json:
            print(
                render.dump_json(
                    {
                        "task_id": outcome.record.task_id.value,
                        "plan_id": plan_id,
                        "state": outcome.record.state.value,
                        "error": None,
                    }
                )
            )
        else:
            print(render.format_task(outcome.record))
        return render.EXIT_CANCELLED
    summary = outcome.record.summary
    if not isinstance(summary, SyncTaskSummary):
        error = outcome.record.error
        if args.json:
            print(
                render.dump_json(
                    {
                        "task_id": outcome.record.task_id.value,
                        "plan_id": plan_id,
                        "state": outcome.record.state.value,
                        "error": None
                        if error is None
                        else {"code": error.code, "message": escape_control(error.message)},
                    }
                )
            )
        else:
            print(render.format_task(outcome.record))
        return render.EXIT_FAILURE
    pending = max(summary.actions_total - summary.completed - summary.failed - summary.uncertain, 0)
    if args.json:
        error = outcome.record.error
        payload = {
            "task_id": outcome.record.task_id.value,
            "plan_id": summary.plan_id or plan_id,
            "state": outcome.record.state.value,
            "completed": summary.completed,
            "failed": summary.failed,
            "uncertain": summary.uncertain,
            "requires_new_plan": summary.requires_new_plan,
            "delete_previews": list(summary.delete_previews),
            "error": None if error is None else {"code": error.code, "message": escape_control(error.message)},
        }
        if summary.deletes_total:
            payload.update(
                {
                    "actions_total": summary.actions_total,
                    "copies_completed": summary.copies_completed,
                    "deletes_total": summary.deletes_total,
                    "deletes_completed": summary.deletes_completed,
                    "deletes_failed": summary.deletes_failed,
                    "deletes_uncertain": summary.deletes_uncertain,
                }
            )
        print(render.dump_json(payload))
    else:
        print(render.format_sync_apply(outcome.record, summary))
    if outcome.record.state is TaskState.FAILED:
        return render.EXIT_FAILURE
    if (
        summary.failed
        or summary.uncertain
        or pending
        or summary.requires_new_plan
        or summary.blocked
        or (summary.delete_previews and summary.deletes_total == 0)
    ):
        return render.EXIT_PARTIAL
    return render.EXIT_OK


async def _sync_inspect(args: argparse.Namespace) -> int:
    plan_id = _plan_id_argument(args)
    stored: StoredSyncPlan | None
    if args.observe:
        async with open_runtime(config_path=args.config, execute=True) as runtime:
            if runtime.sync is None:
                raise InvalidRequestError("sync inspect requires configured devices")
            stored, steps = await runtime.sync.inspect(plan_id)
    else:
        async with (
            open_runtime(config_path=args.config, with_devices=False) as runtime,
            runtime.database.unit_of_work() as uow,
        ):
            stored = await uow.sync.get(plan_id)
            steps = await uow.sync.list_steps(plan_id)
    if stored is None:
        raise InvalidRequestError(f"unknown or unusable sync plan: {plan_id}")
    observations = [
        {
            "action_index": step.action_index,
            "observation": None if step.observation is None else step.observation.value,
        }
        for step in steps
    ]
    delete_actions = [
        {
            "index": len(stored.plan.actions) + index,
            "path": {"slot": delete.path.slot, "relative_path": str(delete.path.path.value)},
            "target": {
                "device_id": delete.target.location.device_id.value,
                "path": delete.target.location.raw_path,
                "size": delete.target.size,
            },
            "leader_device_id": delete.leader_device_id.value,
            "proof": delete.proof,
        }
        for index, delete in enumerate(stored.plan.delete_actions)
    ]
    if args.json:
        payload: dict[str, object] = {
            "plan_id": stored.plan.plan_id,
            "observations": observations,
        }
        if stored.plan.algorithm_version == 3:
            payload["delete_actions"] = delete_actions
            payload["delete_previews"] = [
                {
                    "slot": preview.path.slot,
                    "relative_path": str(preview.path.path.value),
                    "device_id": preview.target.location.device_id.value,
                    "path": preview.target.location.raw_path,
                    "proof": preview.proof,
                }
                for preview in unpromoted_delete_previews(stored.plan)
            ]
        print(render.dump_json(payload))
    else:
        print(render.format_sync_inspect(stored, steps))
    if any(step.observation is not None and step.observation.value == "unknown" for step in steps):
        return render.EXIT_PARTIAL
    return render.EXIT_OK


__all__ = ["_sync_apply", "_sync_inspect", "_sync_plan", "_sync_presenter"]
