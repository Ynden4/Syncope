"""Device scan and music catalog commands."""

from __future__ import annotations

import argparse
import asyncio
import sys

from syncope.application.dto.catalog import TrackCursor
from syncope.application.dto.serialization import track_to_dict
from syncope.application.dto.tasks import (
    CatalogTaskProgress,
    MatchingTaskProgress,
    PlaylistTaskProgress,
    TaskProgress,
)
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.scan import ScanResult
from syncope.ui.cli import render
from syncope.ui.cli.commands.common import PRESENTER_INTERVAL, open_runtime
from syncope.ui.cli.parser import _catalog_device_id, _catalog_track_id


async def _scan(args: argparse.Namespace) -> int:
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
        if isinstance(progress, PlaylistTaskProgress):
            print(render.format_playlist_progress(task_id, progress), file=sys.stderr, flush=True)
        elif isinstance(progress, MatchingTaskProgress):
            print(render.format_matching_progress(task_id, progress), file=sys.stderr, flush=True)
        elif isinstance(progress, TaskProgress):
            print(render.format_progress(task_id, progress), file=sys.stderr, flush=True)
        else:
            print(render.format_catalog_progress(task_id, progress), file=sys.stderr, flush=True)

    async with open_runtime(config_path=args.config, execute=True) as runtime:
        record = await runtime.manager.submit_scan(DeviceId(args.device_id), on_progress=present)
        task_id = record.task_id.value
        if args.json:
            print(f"task {task_id}", file=sys.stderr, flush=True)
        else:
            print(f"Task {task_id}", flush=True)
        try:
            outcome = await runtime.manager.await_result(record.task_id)
        except asyncio.CancelledError:
            # Ctrl+C: cancel the executing task and await transport cleanup.
            cancelled = await runtime.manager.request_cancellation(record.task_id)
            if args.json:
                print(render.dump_json(render.task_json(cancelled)))
            else:
                print(f"Cancelled {task_id}")
            return render.EXIT_CANCELLED
        if args.json:
            print(render.dump_json(render.task_json(outcome.record)))
        else:
            print(render.format_task(outcome.record))
            if isinstance(outcome.result, ScanResult):
                print(f"observed {len(outcome.result.entries)} entries (full list is not persisted)")
        return render.scan_exit_code(outcome.record)


async def _catalog_scan(args: argparse.Namespace) -> int:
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
        if isinstance(progress, PlaylistTaskProgress):
            print(render.format_playlist_progress(task_id, progress), file=sys.stderr, flush=True)
        elif isinstance(progress, CatalogTaskProgress):
            print(render.format_catalog_progress(task_id, progress), file=sys.stderr, flush=True)
        elif isinstance(progress, MatchingTaskProgress):
            print(render.format_matching_progress(task_id, progress), file=sys.stderr, flush=True)
        else:
            print(render.format_progress(task_id, progress), file=sys.stderr, flush=True)

    async with open_runtime(config_path=args.config, execute=True) as runtime:
        record = await runtime.manager.submit_catalog_scan(_catalog_device_id(args.device_id), on_progress=present)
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
                print(render.dump_json(render.task_json(cancelled)))
            else:
                print(f"Cancelled {task_id}")
            return render.EXIT_CANCELLED
        if args.json:
            print(render.dump_json(render.task_json(outcome.record)))
        else:
            print(render.format_task(outcome.record))
        return render.scan_exit_code(outcome.record)


def _catalog_page_args(args: argparse.Namespace) -> tuple[DeviceId | None, TrackCursor | None]:
    device_id = None if args.device is None else _catalog_device_id(args.device)
    cursor = TrackCursor.decode(args.cursor) if args.cursor else None
    return device_id, cursor


async def _catalog_list(args: argparse.Namespace) -> int:
    device_id, cursor = _catalog_page_args(args)
    async with open_runtime(config_path=args.config, with_devices=False) as runtime:
        page = await runtime.music_catalog.list_tracks(
            device_id=device_id,
            limit=args.limit,
            cursor=cursor,
            include_deleted=args.include_deleted,
        )
        catalog_task = await runtime.music_catalog.latest_catalog_task(device_id)
    if args.json:
        print(
            render.dump_json(
                {
                    "items": [track_to_dict(track) for track in page.items],
                    "next_cursor": None if page.next_cursor is None else page.next_cursor.encode(),
                    "catalog_task": None if catalog_task is None else render.task_json(catalog_task),
                }
            )
        )
    else:
        for track in page.items:
            print(render.format_track_line(track))
        if page.next_cursor is not None:
            print(f"next_cursor: {page.next_cursor.encode()}")
    return render.EXIT_OK


async def _catalog_show(args: argparse.Namespace) -> int:
    async with open_runtime(config_path=args.config, with_devices=False) as runtime:
        track = await runtime.music_catalog.get_track(_catalog_track_id(args.track_id))
        catalog_task = await runtime.music_catalog.latest_catalog_task()
    if args.json:
        payload = track_to_dict(track)
        payload["catalog_task"] = None if catalog_task is None else render.task_json(catalog_task)
        print(render.dump_json(payload))
    else:
        print(render.format_track(track))
    return render.EXIT_OK


async def _catalog_search(args: argparse.Namespace) -> int:
    device_id, cursor = _catalog_page_args(args)
    async with open_runtime(config_path=args.config, with_devices=False) as runtime:
        page = await runtime.music_catalog.search_tracks(
            args.text,
            device_id=device_id,
            limit=args.limit,
            cursor=cursor,
            include_deleted=args.include_deleted,
        )
        catalog_task = await runtime.music_catalog.latest_catalog_task(device_id)
    if args.json:
        print(
            render.dump_json(
                {
                    "items": [track_to_dict(track) for track in page.items],
                    "next_cursor": None if page.next_cursor is None else page.next_cursor.encode(),
                    "catalog_task": None if catalog_task is None else render.task_json(catalog_task),
                }
            )
        )
    else:
        for track in page.items:
            print(render.format_track_line(track))
        if page.next_cursor is not None:
            print(f"next_cursor: {page.next_cursor.encode()}")
    return render.EXIT_OK


__all__ = [
    "_catalog_list",
    "_catalog_page_args",
    "_catalog_scan",
    "_catalog_search",
    "_catalog_show",
    "_scan",
]
