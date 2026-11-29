"""Audio synchronization commands."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Awaitable, Callable

from syncope.application.dto.sync import SyncPlanOutcome
from syncope.application.dto.tasks import SyncTaskProgress, SyncTaskSummary, TaskState, escape_control
from syncope.application.errors import InvalidRequestError
from syncope.application.sync.codec import encode_plan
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
        print(
            render.dump_json(
                {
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
            )
        )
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
        or summary.delete_previews
    ):
        return render.EXIT_PARTIAL
    return render.EXIT_OK


async def _sync_inspect(args: argparse.Namespace) -> int:
    plan_id = _plan_id_argument(args)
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
    if args.json:
        print(render.dump_json({"plan_id": stored.plan.plan_id, "observations": observations}))
    else:
        print(render.format_sync_inspect(stored, steps))
    if any(step.observation is not None and step.observation.value == "unknown" for step in steps):
        return render.EXIT_PARTIAL
    return render.EXIT_OK


__all__ = ["_sync_apply", "_sync_inspect", "_sync_plan", "_sync_presenter"]
