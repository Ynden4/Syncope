"""Playlist discovery and synchronization commands."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

from syncope.application.dto.tasks import (
    PlaylistSyncTaskProgress,
    PlaylistSyncTaskSummary,
    TaskState,
    escape_control,
)
from syncope.application.errors import InvalidRequestError
from syncope.application.playlists.sync.errors import PlaylistSyncPlanNotFoundError
from syncope.application.playlists.sync.models import CreatedPairLink
from syncope.application.playlists.sync.ports import (
    PlaylistDiscoveryOutcome,
    PlaylistSyncApplyOutcome,
    PlaylistSyncPlanOutcome,
)
from syncope.domain.devices.models import DeviceId
from syncope.ui.cli import render
from syncope.ui.cli.commands.common import (
    PRESENTER_INTERVAL,
    _require_plan_id,
    open_runtime,
)
from syncope.ui.cli.serialization import _issue_json, _plan_json, _proposal_json


def _playlist_sync_presenter(last_print: list[float]) -> Callable[[PlaylistSyncTaskProgress], Awaitable[None]]:
    async def present(progress: PlaylistSyncTaskProgress) -> None:
        now = asyncio.get_running_loop().time()
        if now - last_print[0] < PRESENTER_INTERVAL:
            return
        last_print[0] = now
        print(
            f"playlist sync: pairs={progress.pairs_done}/{progress.pairs_total} "
            f"writes={progress.writes_done}/{progress.writes_total} blocked={progress.blocked_pairs}",
            file=sys.stderr,
            flush=True,
        )

    return present


async def _playlists_discover(args: argparse.Namespace) -> int:
    last_print = [0.0]
    async with open_runtime(config_path=args.config, execute=True, with_playlist_sync=True) as runtime:
        if runtime.playlist_sync is None:
            raise InvalidRequestError("playlist discovery requires configured devices")
        record = await runtime.manager.submit_playlist_discover(
            DeviceId(args.left_device),
            DeviceId(args.right_device),
            save=args.save,
            accept_unverified=args.accept_unverified,
            on_progress=_playlist_sync_presenter(last_print),
        )
        outcome = await runtime.manager.await_result(record.task_id)
    result = outcome.result
    if not isinstance(result, PlaylistDiscoveryOutcome):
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
    report = result.report
    if args.json:
        print(
            render.dump_json(
                {
                    "task_id": outcome.record.task_id.value,
                    "saved_count": report.saved_count,
                    "complete": report.complete,
                    "proposals": [_proposal_json(proposal) for proposal in report.proposals],
                }
            )
        )
    else:
        print(render.format_task(outcome.record))
        for proposal in report.proposals:
            print(
                f"{proposal.status} {proposal.score_bps / 100:5.1f}% {proposal.matched_by}: "
                f"{escape_control(proposal.left.location.raw_path)} <-> "
                f"{escape_control(proposal.right.location.raw_path)}"
            )
        print(f"saved: {report.saved_count}")
    return render.EXIT_OK if report.complete else render.EXIT_PARTIAL


async def _playlists_sync_plan(args: argparse.Namespace) -> int:
    last_print = [0.0]
    async with open_runtime(config_path=args.config, execute=True, with_playlist_sync=True) as runtime:
        if runtime.playlist_sync is None:
            raise InvalidRequestError("playlist sync planning requires configured devices")
        record = await runtime.manager.submit_playlist_sync_plan(
            DeviceId(args.left_device),
            DeviceId(args.right_device),
            pair_id=args.pair,
            on_progress=_playlist_sync_presenter(last_print),
        )
        outcome = await runtime.manager.await_result(record.task_id)
    result = outcome.result
    if not isinstance(result, PlaylistSyncPlanOutcome):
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
                    "plan": _plan_json(plan),
                    "apply_available": result.apply_available,
                }
            )
        )
    else:
        print(render.format_task(outcome.record))
        print(render.format_playlist_sync_plan(plan))
    if any(pair.blocking for pair in plan.pairs):
        return render.EXIT_PARTIAL
    return render.EXIT_OK


async def _playlists_sync_apply(args: argparse.Namespace) -> int:
    plan_id = _require_plan_id(args.plan_id)
    last_print = [0.0]
    async with open_runtime(config_path=args.config, execute=True, with_playlist_sync=True) as runtime:
        if runtime.playlist_sync is None:
            raise InvalidRequestError("playlist sync apply requires configured devices")
        stored = await runtime.manager.get_playlist_plan(plan_id)
        if stored is None:
            raise PlaylistSyncPlanNotFoundError(f"unknown or unusable playlist sync plan: {plan_id}")
        plan = stored.plan
        record = await runtime.manager.submit_playlist_sync_apply(
            plan_id,
            on_progress=_playlist_sync_presenter(last_print),
        )
        outcome = await runtime.manager.await_result(record.task_id)
        steps = await runtime.manager.playlist_steps(plan_id)
    summary = outcome.record.summary
    result = outcome.result
    if not isinstance(summary, PlaylistSyncTaskSummary) or not isinstance(result, PlaylistSyncApplyOutcome):
        if args.json:
            error = outcome.record.error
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
        return render.scan_exit_code(outcome.record)
    write_by_index = tuple(
        sorted(plan.writes, key=lambda write: (write.pair_id, write.target.location.device_id.value))
    )
    steps_json = [
        {
            "action_index": step.action_index,
            "state": step.state.value,
            "code": step.code,
            "backup_available": step.backup_sha256 is not None,
            "observation": None if step.observation is None else step.observation.value,
        }
        for step in steps
    ]
    pending_pairs = {
        write_by_index[index].pair_id
        for index, step in enumerate(steps)
        if step.state.value == "pending" and index < len(write_by_index)
    }
    blocked_pairs = [
        {"pair_id": pair.pair_id, "issues": [_issue_json(issue) for issue in pair.issues]}
        for pair in plan.pairs
        if pair.blocking or pair.pair_id in pending_pairs
    ]
    rescan_devices = sorted(
        {
            write_by_index[index].target.location.device_id.value
            for index, step in enumerate(steps)
            if step.state.value == "done" and index < len(write_by_index)
        }
    )
    if args.json:
        error = outcome.record.error
        print(
            render.dump_json(
                {
                    "task_id": outcome.record.task_id.value,
                    "plan_id": plan_id,
                    "state": outcome.record.state.value,
                    "steps": steps_json,
                    "blocked_pairs": blocked_pairs,
                    "requires_new_plan": summary.requires_new_plan,
                    "rescan_device_ids": rescan_devices,
                    "error": None if error is None else {"code": error.code, "message": escape_control(error.message)},
                }
            )
        )
    else:
        print(render.format_playlist_sync_apply(outcome.record, plan, steps, summary))
    if outcome.record.state is TaskState.FAILED:
        codes = {step.code for step in steps if step.code is not None}
        if codes and codes <= {"replace_unavailable", "create_unavailable"}:
            return render.EXIT_PARTIAL
        return render.EXIT_FAILURE
    if not summary.complete or summary.requires_new_plan or summary.failed or summary.uncertain:
        return render.EXIT_PARTIAL
    return render.EXIT_OK


async def _playlists_sync_inspect(args: argparse.Namespace) -> int:
    plan_id = _require_plan_id(args.plan_id)
    backup_dir = None if args.backup_dir is None else Path(args.backup_dir)
    async with open_runtime(config_path=args.config, execute=True, with_playlist_sync=True) as runtime:
        if runtime.playlist_sync is None:
            raise InvalidRequestError("playlist sync inspect requires configured devices")
        stored = await runtime.manager.get_playlist_plan(plan_id)
        plan = None if stored is None else stored.plan
        outcome = await runtime.manager.inspect_playlist_sync(plan_id, backup_dir=backup_dir)
    report = outcome.report
    writes = (
        ()
        if plan is None
        else tuple(sorted(plan.writes, key=lambda write: (write.pair_id, write.target.location.device_id.value)))
    )

    def link_for(action_index: int) -> CreatedPairLink | None:
        if action_index >= len(writes):
            return None
        return writes[action_index].link

    def link_json(link: CreatedPairLink | None) -> dict[str, str] | None:
        if link is None:
            return None
        return {device_id: escape_control(ref.path) for device_id, ref in sorted(link.desired.refs.items())}

    if args.json:
        print(
            render.dump_json(
                {
                    "plan_id": plan_id,
                    "steps": [
                        {
                            "action_index": item.action_index,
                            "observation": item.observation.value,
                            "backup_available": item.backup_available,
                            "link_state": item.link_state,
                            "link": link_json(link_for(item.action_index)),
                        }
                        for item in report.observations
                    ],
                    "exported": list(report.exported),
                }
            )
        )
    else:
        for item in report.observations:
            backup = " backup=available" if item.backup_available else ""
            link_text = "" if item.link_state is None else f" link={item.link_state}"
            print(f"step {item.action_index}: observation={item.observation.value}{backup}{link_text}")
            created_link = link_for(item.action_index)
            if item.link_state == "missing" and created_link is not None:
                for device_id, ref in sorted(created_link.desired.refs.items()):
                    print(f"  link device={device_id} path={escape_control(ref.path)}")
        for path in report.exported:
            print(f"backup: {escape_control(path)}")
    if any(item.observation.value in ("divergent", "absent", "unknown") for item in report.observations):
        return render.EXIT_PARTIAL
    if any(item.link_state == "missing" for item in report.observations):
        return render.EXIT_PARTIAL
    return render.EXIT_OK


__all__ = [
    "_playlist_sync_presenter",
    "_playlists_discover",
    "_playlists_sync_apply",
    "_playlists_sync_inspect",
    "_playlists_sync_plan",
]
