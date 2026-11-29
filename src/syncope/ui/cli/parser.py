"""Argument parser and identifier converters for the CLI."""

from __future__ import annotations

import argparse

from syncope.application.dto.catalog import DEFAULT_CATALOG_LIMIT
from syncope.application.dto.playlists import DEFAULT_PLAYLIST_LIMIT
from syncope.application.dto.tasks import TaskState
from syncope.application.errors import InvalidRequestError
from syncope.domain.devices.models import DeviceId
from syncope.domain.playlists.models import PlaylistId
from syncope.domain.tracks.models import TrackId
from syncope.exceptions import DomainError

DEFAULT_LIMIT = 50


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
    playlists_discover.add_argument(
        "--accept-unverified",
        action="store_true",
        help="with --save, explicitly accept unverified name matches",
    )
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


def _playlist_id(text: str) -> PlaylistId:
    try:
        return PlaylistId(text)
    except DomainError as exc:
        raise InvalidRequestError("invalid playlist id") from exc


__all__ = [
    "DEFAULT_LIMIT",
    "_add_catalog_page_arguments",
    "_catalog_device_id",
    "_catalog_track_id",
    "_playlist_id",
    "build_parser",
]
