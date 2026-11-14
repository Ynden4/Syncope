"""Thin argparse CLI for the task/device vertical slice (ADR-0026).

Commands: `devices list|show`, `scan DEVICE_ID`, `tasks list|show|journal`.
The scan runs in the foreground: Ctrl+C cancels the executing task, its cleanup
is awaited and no background execution survives the process.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence

from syncope.application.dto.serialization import card_to_dict
from syncope.application.dto.tasks import TaskCursor, TaskId, TaskProgress, TaskState, escape_control
from syncope.application.errors import (
    ExecutorBusyError,
    InvalidRequestError,
    InvalidTaskDataError,
    TaskJournalError,
)
from syncope.bootstrap.runtime import open_runtime
from syncope.config.errors import ConfigError
from syncope.db.errors import DatabaseError
from syncope.domain.devices.models import DeviceId
from syncope.exceptions import SyncopeBaseError
from syncope.logging.errors import LoggingError
from syncope.ui.cli import render

DEFAULT_LIMIT = 50
PRESENTER_INTERVAL = 0.5


def build_parser() -> argparse.ArgumentParser:
    """Standard-library argument parser; no CLI framework."""
    parser = argparse.ArgumentParser(prog="syncope", description="Syncope device scans and task journal")
    parser.add_argument("--config", help="path to config.yaml (defaults to SYNCOPE_CONFIG or config/config.yaml)")
    subcommands = parser.add_subparsers(dest="command", required=True)

    devices = subcommands.add_parser("devices", help="configured device registry")
    device_commands = devices.add_subparsers(dest="subcommand", required=True)
    device_list = device_commands.add_parser("list", help="list devices and last scan summaries")
    device_list.add_argument("--json", action="store_true", help="write one JSON document to stdout")
    device_show = device_commands.add_parser("show", help="show one device")
    device_show.add_argument("device_id")
    device_show.add_argument("--json", action="store_true", help="write one JSON document to stdout")

    scan = subcommands.add_parser("scan", help="scan one device in the foreground")
    scan.add_argument("device_id")
    scan.add_argument("--json", action="store_true", help="write one JSON document to stdout")

    tasks = subcommands.add_parser("tasks", help="task history")
    task_commands = tasks.add_subparsers(dest="subcommand", required=True)
    task_list = task_commands.add_parser("list", help="list task history")
    task_list.add_argument("--state", choices=[state.value for state in TaskState])
    task_list.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    task_list.add_argument("--cursor")
    task_list.add_argument("--json", action="store_true", help="write one JSON document to stdout")
    task_show = task_commands.add_parser("show", help="show one task")
    task_show.add_argument("task_id")
    task_show.add_argument("--json", action="store_true", help="write one JSON document to stdout")
    journal = task_commands.add_parser("journal", help="list durable task events")
    journal.add_argument("task_id")
    journal.add_argument("--limit", type=int, default=100)
    journal.add_argument("--after-sequence", type=int, default=0)
    journal.add_argument("--json", action="store_true", help="write one JSON document to stdout")
    return parser


async def _devices_list(args: argparse.Namespace) -> int:
    async with open_runtime(config_path=args.config) as runtime:
        cards = await runtime.catalog.list_devices()
    if args.json:
        print(render.dump_json(render.devices_json(cards)))
    else:
        for card in cards:
            print(render.format_device_line(card))
    return render.EXIT_OK


async def _devices_show(args: argparse.Namespace) -> int:
    async with open_runtime(config_path=args.config) as runtime:
        card = await runtime.catalog.show_device(DeviceId(args.device_id))
    if args.json:
        print(render.dump_json(card_to_dict(card)))
    else:
        print(render.format_device_card(card))
    return render.EXIT_OK


async def _scan(args: argparse.Namespace) -> int:
    last_print = 0.0
    task_id = ""

    async def present(progress: TaskProgress) -> None:
        nonlocal last_print
        now = asyncio.get_running_loop().time()
        if now - last_print < PRESENTER_INTERVAL:
            return
        last_print = now
        print(render.format_progress(task_id, progress), file=sys.stderr, flush=True)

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
            if outcome.result is not None:
                print(f"observed {len(outcome.result.entries)} entries (full list is not persisted)")
        return render.scan_exit_code(outcome.record)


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


_HANDLERS = {
    ("devices", "list"): _devices_list,
    ("devices", "show"): _devices_show,
    ("scan", None): _scan,
    ("tasks", "list"): _tasks_list,
    ("tasks", "show"): _tasks_show,
    ("tasks", "journal"): _tasks_journal,
}


def _exit_code(exc: BaseException) -> int:
    if isinstance(exc, ExecutorBusyError):
        return render.EXIT_BUSY
    if isinstance(exc, (ConfigError, InvalidRequestError, InvalidTaskDataError, ValueError)):
        return render.EXIT_INVALID
    if isinstance(exc, (TaskJournalError, DatabaseError, LoggingError, SyncopeBaseError)):
        return render.EXIT_FAILURE
    return render.EXIT_FAILURE


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments, run one command and map failures to exit codes."""
    args = build_parser().parse_args(argv)
    handler = _HANDLERS[(args.command, getattr(args, "subcommand", None))]
    try:
        return asyncio.run(handler(args))
    except KeyboardInterrupt:
        return render.EXIT_CANCELLED
    except Exception as exc:  # mapped to the documented exit codes
        print(f"error: {escape_control(str(exc))}", file=sys.stderr)
        if args.json:
            print(render.dump_json({"error": {"type": type(exc).__name__, "message": escape_control(str(exc))}}))
        return _exit_code(exc)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
