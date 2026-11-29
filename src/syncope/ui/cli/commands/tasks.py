"""Task journal commands."""

from __future__ import annotations

import argparse

from syncope.application.dto.tasks import TaskCursor, TaskId, TaskState
from syncope.ui.cli import render
from syncope.ui.cli.commands.common import open_runtime


async def _tasks_list(args: argparse.Namespace) -> int:
    cursor = TaskCursor.decode(args.cursor) if args.cursor else None
    async with open_runtime(config_path=args.config, with_devices=False) as runtime:
        page = await runtime.manager.list_tasks(
            state=TaskState(args.state) if args.state else None,
            limit=args.limit,
            cursor=cursor,
        )
    if args.json:
        payload = {
            "items": [render.task_json(record) for record in page.items],
            "next_cursor": None if page.next_cursor is None else page.next_cursor.encode(),
        }
        print(render.dump_json(payload))
    else:
        for record in page.items:
            print(render.format_task_line(record))
        if page.next_cursor is not None:
            print(f"next_cursor: {page.next_cursor.encode()}")
    return render.EXIT_OK


async def _tasks_show(args: argparse.Namespace) -> int:
    async with open_runtime(config_path=args.config, with_devices=False) as runtime:
        record = await runtime.manager.get(TaskId(args.task_id))
    if args.json:
        print(render.dump_json(render.task_json(record)))
    else:
        print(render.format_task(record))
    return render.EXIT_OK


async def _tasks_journal(args: argparse.Namespace) -> int:
    async with open_runtime(config_path=args.config, with_devices=False) as runtime:
        events = await runtime.manager.journal(
            TaskId(args.task_id),
            limit=args.limit,
            after_sequence=args.after_sequence,
        )
    if args.json:
        print(render.dump_json(render.events_json(events)))
    else:
        for event in events:
            print(render.format_event(event))
    return render.EXIT_OK


__all__ = ["_tasks_journal", "_tasks_list", "_tasks_show"]
