"""Playlist import and query commands."""

from __future__ import annotations

import argparse
import asyncio
import sys

from syncope.application.dto.playlists import PlaylistCursor
from syncope.application.dto.serialization import playlist_details_to_dict, playlist_header_to_dict
from syncope.application.dto.tasks import (
    CatalogTaskProgress,
    MatchingTaskProgress,
    PlaylistTaskProgress,
    TaskProgress,
)
from syncope.ui.cli import render
from syncope.ui.cli.commands.common import PRESENTER_INTERVAL, open_runtime
from syncope.ui.cli.parser import _catalog_device_id, _playlist_id


async def _playlists_scan(args: argparse.Namespace) -> int:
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
        record = await runtime.manager.submit_playlist_scan(_catalog_device_id(args.device_id), on_progress=present)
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


async def _playlists_list(args: argparse.Namespace) -> int:
    device_id = None if args.device is None else _catalog_device_id(args.device)
    cursor = PlaylistCursor.decode(args.cursor) if args.cursor else None
    async with open_runtime(config_path=args.config, with_devices=False) as runtime:
        page = await runtime.playlists.list_playlists(device_id=device_id, limit=args.limit, cursor=cursor)
    if args.json:
        print(
            render.dump_json(
                {
                    "items": [playlist_header_to_dict(header) for header in page.items],
                    "next_cursor": None if page.next_cursor is None else page.next_cursor.encode(),
                }
            )
        )
    else:
        for header in page.items:
            print(render.format_playlist_line(header))
        if page.next_cursor is not None:
            print(f"next_cursor: {page.next_cursor.encode()}")
    return render.EXIT_OK


async def _playlists_show(args: argparse.Namespace) -> int:
    async with open_runtime(config_path=args.config, with_devices=False) as runtime:
        details = await runtime.playlists.get_playlist(_playlist_id(args.playlist_id))
    if args.json:
        print(render.dump_json(playlist_details_to_dict(details)))
    else:
        print(render.format_playlist(details))
    return render.EXIT_OK


__all__ = ["_playlists_list", "_playlists_scan", "_playlists_show"]
