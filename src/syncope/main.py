"""Thin argparse CLI for the task/device vertical slice (ADR-0026).

Commands: `devices list|show`, `scan DEVICE_ID`, `tasks list|show|journal`.
The scan runs in the foreground: Ctrl+C cancels the executing task, its cleanup
is awaited and no background execution survives the process.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import cast

from syncope.application.dto.catalog import DEFAULT_CATALOG_LIMIT, TrackCursor
from syncope.application.dto.playlists import DEFAULT_PLAYLIST_LIMIT, PlaylistCursor
from syncope.application.dto.serialization import (
    card_to_dict,
    playlist_details_to_dict,
    playlist_header_to_dict,
    track_to_dict,
)
from syncope.application.dto.sync import SyncPlanOutcome
from syncope.application.dto.tasks import (
    CatalogTaskProgress,
    MatchingTaskProgress,
    PlaylistSyncTaskProgress,
    PlaylistSyncTaskSummary,
    PlaylistTaskProgress,
    SyncTaskProgress,
    SyncTaskSummary,
    TaskCursor,
    TaskId,
    TaskProgress,
    TaskState,
    escape_control,
)
from syncope.application.errors import (
    DeviceBusyError,
    ExecutorBusyError,
    InvalidRequestError,
    InvalidTaskDataError,
    SyncPlanConsumedError,
    TaskJournalError,
)
from syncope.application.matching.ports import MatchingOutcome
from syncope.application.playlists.sync.codec import encode_plan as encode_playlist_plan
from syncope.application.playlists.sync.discovery import DiscoveryLimitError, PlaylistPairProposal
from syncope.application.playlists.sync.models import (
    FrozenPlaylistPlan,
    Issue,
    PlaylistSyncPlanConsumedError,
    PlaylistSyncPlanNotFoundError,
)
from syncope.application.playlists.sync.ports import (
    PlaylistDiscoveryOutcome,
    PlaylistSyncApplyOutcome,
    PlaylistSyncPlanOutcome,
)
from syncope.application.sync.codec import encode_plan
from syncope.bootstrap.runtime import open_runtime
from syncope.config.errors import ConfigError
from syncope.db.errors import DatabaseError
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.scan import ScanResult
from syncope.domain.playlists.models import PlaylistId
from syncope.domain.tracks.models import TrackId
from syncope.exceptions import DomainError, SyncopeBaseError
from syncope.logging.errors import LoggingError
from syncope.ui.cli import render

DEFAULT_LIMIT = 50
PRESENTER_INTERVAL = 0.5


def _add_catalog_page_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--device", help="restrict to one device id")
    parser.add_argument("--limit", type=int, default=DEFAULT_CATALOG_LIMIT)
    parser.add_argument("--cursor", help="opaque continuation cursor")
    parser.add_argument("--include-deleted", action="store_true", help="include soft-deleted tracks")
    parser.add_argument("--json", action="store_true", help="write one JSON document to stdout")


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

    catalog = subcommands.add_parser("catalog", help="music catalog ingestion and queries")
    catalog_commands = catalog.add_subparsers(dest="subcommand", required=True)
    catalog_scan = catalog_commands.add_parser("scan", help="catalog one device in the foreground")
    catalog_scan.add_argument("device_id")
    catalog_scan.add_argument("--json", action="store_true", help="write one JSON document to stdout")
    catalog_list = catalog_commands.add_parser("list", help="list catalogued tracks")
    _add_catalog_page_arguments(catalog_list)
    catalog_show = catalog_commands.add_parser("show", help="show one track with location facts")
    catalog_show.add_argument("track_id")
    catalog_show.add_argument("--json", action="store_true", help="write one JSON document to stdout")
    catalog_search = catalog_commands.add_parser("search", help="literal substring search in the catalog")
    catalog_search.add_argument("text")
    _add_catalog_page_arguments(catalog_search)

    playlists = subcommands.add_parser("playlists", help="playlist import and queries")
    playlist_commands = playlists.add_subparsers(dest="subcommand", required=True)
    playlists_scan = playlist_commands.add_parser("scan", help="import M3U8 playlists of one device")
    playlists_scan.add_argument("device_id")
    playlists_scan.add_argument("--json", action="store_true", help="write one JSON document to stdout")
    playlists_list = playlist_commands.add_parser("list", help="list imported playlists")
    playlists_list.add_argument("--device", help="restrict to one device id")
    playlists_list.add_argument("--limit", type=int, default=DEFAULT_PLAYLIST_LIMIT)
    playlists_list.add_argument("--cursor", help="opaque continuation cursor")
    playlists_list.add_argument("--json", action="store_true", help="write one JSON document to stdout")
    playlists_show = playlist_commands.add_parser("show", help="show one playlist and its entry positions")
    playlists_show.add_argument("playlist_id")
    playlists_show.add_argument("--json", action="store_true", help="write one JSON document to stdout")
    playlists_discover = playlist_commands.add_parser("discover", help="discover automatic playlist pairs")
    playlists_discover.add_argument("--left-device", required=True, help="first device id")
    playlists_discover.add_argument("--right-device", required=True, help="second device id")
    playlists_discover.add_argument("--save", action="store_true", help="append eligible auto pairs to YAML")
    playlists_discover.add_argument("--json", action="store_true", help="write one JSON document to stdout")
    playlists_sync = playlist_commands.add_parser("sync", help="plan, apply and inspect playlist sync")
    playlist_sync_commands = playlists_sync.add_subparsers(dest="action", required=True)
    playlist_sync_plan = playlist_sync_commands.add_parser("plan", help="seal a dry playlist sync plan")
    playlist_sync_plan.add_argument("--left-device", required=True)
    playlist_sync_plan.add_argument("--right-device", required=True)
    playlist_sync_plan.add_argument("--pair", help="restrict to one playlist pair id")
    playlist_sync_plan.add_argument("--json", action="store_true")
    playlist_sync_apply = playlist_sync_commands.add_parser("apply", help="apply a sealed playlist sync plan")
    playlist_sync_apply.add_argument("plan_id")
    playlist_sync_apply.add_argument("--json", action="store_true")
    playlist_sync_inspect = playlist_sync_commands.add_parser("inspect", help="inspect current playlist bytes")
    playlist_sync_inspect.add_argument("plan_id")
    playlist_sync_inspect.add_argument("--backup-dir", help="export stored originals to this directory")
    playlist_sync_inspect.add_argument("--json", action="store_true")

    matching = subcommands.add_parser("matching", help="match catalogued tracks between two devices")
    matching_commands = matching.add_subparsers(dest="subcommand", required=True)
    matching_run = matching_commands.add_parser("run", help="run one durable matching task")
    matching_run.add_argument("--local-device", required=True, help="local device id")
    matching_run.add_argument("--remote-device", required=True, help="remote device id")
    matching_run.add_argument("--pair", help="restrict both sides to one directory pair")
    matching_run.add_argument("--json", action="store_true", help="write one JSON document to stdout")

    sync = subcommands.add_parser("sync", help="build, apply and inspect sealed synchronization plans")
    sync_commands = sync.add_subparsers(dest="subcommand", required=True)
    sync_plan = sync_commands.add_parser("plan", help="observe two devices and store a dry plan")
    sync_plan.add_argument("--left-device", required=True, help="first device id")
    sync_plan.add_argument("--right-device", required=True, help="second device id")
    scope = sync_plan.add_mutually_exclusive_group()
    scope.add_argument("--slot", help="restrict the plan to one library slot")
    scope.add_argument("--pair", help="restrict the plan to one directory pair id")
    sync_plan.add_argument("--json", action="store_true", help="write one JSON document to stdout")
    sync_apply = sync_commands.add_parser("apply", help="apply the COPY actions of one stored plan")
    sync_apply.add_argument("plan_id", nargs="?", help="sealed plan id (32 lowercase hex)")
    sync_apply.add_argument("--plan-id", dest="plan_id_option", help="sealed plan id (32 lowercase hex)")
    sync_apply.add_argument("--json", action="store_true", help="write one JSON document to stdout")
    sync_inspect = sync_commands.add_parser("inspect", help="read one stored plan and its step ledger")
    sync_inspect.add_argument("plan_id", nargs="?", help="sealed plan id (32 lowercase hex)")
    sync_inspect.add_argument("--plan-id", dest="plan_id_option", help="sealed plan id (32 lowercase hex)")
    sync_inspect.add_argument("--json", action="store_true", help="write one JSON document to stdout")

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
        cards = await runtime.device_catalog.list_devices()
    if args.json:
        print(render.dump_json(render.devices_json(cards)))
    else:
        for card in cards:
            print(render.format_device_line(card))
    return render.EXIT_OK


async def _devices_show(args: argparse.Namespace) -> int:
    async with open_runtime(config_path=args.config) as runtime:
        card = await runtime.device_catalog.show_device(DeviceId(args.device_id))
    if args.json:
        print(render.dump_json(card_to_dict(card)))
    else:
        print(render.format_device_card(card))
    return render.EXIT_OK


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


def _catalog_device_id(text: str) -> DeviceId:
    try:
        return DeviceId(text)
    except DomainError as exc:
        raise InvalidRequestError("invalid device id") from exc


def _catalog_track_id(text: str) -> TrackId:
    try:
        return TrackId(text)
    except DomainError as exc:
        raise InvalidRequestError("invalid track id") from exc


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


def _playlist_id(text: str) -> PlaylistId:
    try:
        return PlaylistId(text)
    except DomainError as exc:
        raise InvalidRequestError("invalid playlist id") from exc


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


_PLAN_ID_CHARS = frozenset("0123456789abcdef")


def _require_plan_id(value: str) -> str:
    if len(value) != 32 or any(char not in _PLAN_ID_CHARS for char in value):
        raise InvalidRequestError("plan id must be 32 lowercase hex characters")
    return value


def _plan_id_argument(args: argparse.Namespace) -> str:
    positional = getattr(args, "plan_id", None)
    option = getattr(args, "plan_id_option", None)
    if positional is not None and option is not None:
        raise InvalidRequestError("plan id must be supplied once")
    value = positional if positional is not None else option
    if value is None:
        raise InvalidRequestError("plan id is required")
    return _require_plan_id(value)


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


def _proposal_json(proposal: PlaylistPairProposal) -> dict[str, object]:
    return {
        "left": {
            "device_id": proposal.left.device_id.value,
            "path": escape_control(proposal.left.location.raw_path),
        },
        "right": {
            "device_id": proposal.right.device_id.value,
            "path": escape_control(proposal.right.location.raw_path),
        },
        "score_bps": proposal.score_bps,
        "matched_by": proposal.matched_by,
        "status": proposal.status,
    }


def _plan_json(plan: FrozenPlaylistPlan) -> dict[str, object]:
    """Plan wire without the raw M3U8 body."""
    payload = cast(dict[str, object], json.loads(encode_playlist_plan(plan)))
    writes = cast(list[dict[str, object]], payload.get("writes", ()))
    for write in writes:
        write.pop("output_utf8", None)
    return payload


def _issue_json(issue: Issue) -> dict[str, object]:
    return {
        "code": issue.code,
        "device_id": None if issue.device_id is None else issue.device_id.value,
        "line": issue.line,
        "blocking": issue.blocking,
    }


async def _playlists_discover(args: argparse.Namespace) -> int:
    last_print = [0.0]
    async with open_runtime(config_path=args.config, execute=True, with_playlist_sync=True) as runtime:
        if runtime.playlist_sync is None:
            raise InvalidRequestError("playlist discovery requires configured devices")
        record = await runtime.manager.submit_playlist_discover(
            DeviceId(args.left_device),
            DeviceId(args.right_device),
            save=args.save,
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
        if codes and codes <= {"replace_unavailable"}:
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
        outcome = await runtime.manager.inspect_playlist_sync(plan_id, backup_dir=backup_dir)
    report = outcome.report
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
            print(f"step {item.action_index}: observation={item.observation.value}{backup}")
        for path in report.exported:
            print(f"backup: {escape_control(path)}")
    if any(item.observation.value in ("divergent", "absent", "unknown") for item in report.observations):
        return render.EXIT_PARTIAL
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
    ("catalog", "scan"): _catalog_scan,
    ("catalog", "list"): _catalog_list,
    ("catalog", "show"): _catalog_show,
    ("catalog", "search"): _catalog_search,
    ("playlists", "scan"): _playlists_scan,
    ("playlists", "list"): _playlists_list,
    ("playlists", "show"): _playlists_show,
    ("playlists", "discover"): _playlists_discover,
    ("playlists-sync", "plan"): _playlists_sync_plan,
    ("playlists-sync", "apply"): _playlists_sync_apply,
    ("playlists-sync", "inspect"): _playlists_sync_inspect,
    ("matching", "run"): _matching_run,
    ("sync", "plan"): _sync_plan,
    ("sync", "apply"): _sync_apply,
    ("sync", "inspect"): _sync_inspect,
    ("tasks", "list"): _tasks_list,
    ("tasks", "show"): _tasks_show,
    ("tasks", "journal"): _tasks_journal,
}


def _exit_code(exc: BaseException) -> int:
    if isinstance(exc, (ExecutorBusyError, DeviceBusyError)):
        return render.EXIT_BUSY
    if isinstance(exc, (SyncPlanConsumedError, PlaylistSyncPlanConsumedError, PlaylistSyncPlanNotFoundError)):
        return render.EXIT_INVALID
    if isinstance(exc, DiscoveryLimitError):
        return render.EXIT_PARTIAL
    if isinstance(exc, (ConfigError, InvalidRequestError, InvalidTaskDataError, ValueError)):
        return render.EXIT_INVALID
    if isinstance(exc, (TaskJournalError, DatabaseError, LoggingError, SyncopeBaseError)):
        return render.EXIT_FAILURE
    return render.EXIT_FAILURE


def _configure_stdio() -> None:
    """Emit UTF-8 JSON and paths even when the Windows console uses a legacy code page."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            continue


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments, run one command and map failures to exit codes."""
    _configure_stdio()
    args = build_parser().parse_args(argv)
    if args.command == "playlists" and getattr(args, "subcommand", None) == "sync":
        handler = _HANDLERS[("playlists-sync", args.action)]
    else:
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
