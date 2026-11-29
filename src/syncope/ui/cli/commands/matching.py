"""Matching command."""

from __future__ import annotations

import argparse
import asyncio
import sys

from syncope.application.dto.tasks import (
    CatalogTaskProgress,
    MatchingTaskProgress,
    PlaylistTaskProgress,
    TaskProgress,
)
from syncope.application.matching.ports import MatchingOutcome
from syncope.ui.cli import render
from syncope.ui.cli.commands.common import PRESENTER_INTERVAL, open_runtime
from syncope.ui.cli.parser import _catalog_device_id


async def _matching_run(args: argparse.Namespace) -> int:
    last_print = 0.0
    task_id = ""

    async def present(
        progress: TaskProgress | CatalogTaskProgress | PlaylistTaskProgress | MatchingTaskProgress,
    ) -> None:
        nonlocal last_print
        now = asyncio.get_running_loop().time()
        if now - last_print < PRESENTER_INTERVAL:
            return
        last_print = now
        if isinstance(progress, MatchingTaskProgress):
            print(render.format_matching_progress(task_id, progress), file=sys.stderr, flush=True)
        elif isinstance(progress, PlaylistTaskProgress):
            print(render.format_playlist_progress(task_id, progress), file=sys.stderr, flush=True)
        elif isinstance(progress, CatalogTaskProgress):
            print(render.format_catalog_progress(task_id, progress), file=sys.stderr, flush=True)
        else:
            print(render.format_progress(task_id, progress), file=sys.stderr, flush=True)

    async with open_runtime(config_path=args.config, execute=True) as runtime:
        record = await runtime.manager.submit_matching(
            _catalog_device_id(args.local_device),
            _catalog_device_id(args.remote_device),
            pair_id=args.pair,
            on_progress=present,
        )
        task_id = record.task_id.value
        if args.json:
            print(f"task {task_id}", file=sys.stderr, flush=True)
        else:
            print(f"Task {task_id}", flush=True)
        try:
            outcome = await runtime.manager.await_result(record.task_id)
        except asyncio.CancelledError:
            cancelled = await runtime.manager.request_cancellation(record.task_id)
            if args.json:
                print(render.dump_json({"task": render.task_json(cancelled), "report": None}))
            else:
                print(f"Cancelled {task_id}")
            return render.EXIT_CANCELLED
        report = outcome.result if isinstance(outcome.result, MatchingOutcome) else None
        if args.json:
            print(
                render.dump_json(
                    {
                        "task": render.task_json(outcome.record),
                        "report": None if report is None else render.matching_report_json(report),
                    }
                )
            )
        else:
            print(render.format_task(outcome.record))
            if report is not None:
                print(render.format_matching_report(report))
        return render.scan_exit_code(outcome.record)


__all__ = ["_matching_run"]
