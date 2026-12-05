"""Thin argparse CLI for the task/device vertical slice (ADR-0026).

Commands: `devices list|show`, `scan DEVICE_ID`, `tasks list|show|journal`.
The scan runs in the foreground: Ctrl+C cancels the executing task, its cleanup
is awaited and no background execution survives the process.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Sequence

from syncope.application.dto.tasks import escape_control
from syncope.bootstrap.runtime import open_runtime
from syncope.ui.cli import render
from syncope.ui.cli.commands.catalog import (
    _catalog_list,
    _catalog_scan,
    _catalog_search,
    _catalog_show,
    _scan,
)
from syncope.ui.cli.commands.deletion import (
    _delete_apply,
    _delete_db_playlist,
    _delete_db_track,
    _delete_inspect,
    _delete_omni,
    _delete_playlist_device,
    _delete_resume,
    _delete_track_device,
)
from syncope.ui.cli.commands.devices import _devices_list, _devices_show
from syncope.ui.cli.commands.full_sync import _full_sync_run
from syncope.ui.cli.commands.matching import _matching_run
from syncope.ui.cli.commands.playlist_sync import (
    _playlists_discover,
    _playlists_sync_apply,
    _playlists_sync_inspect,
    _playlists_sync_plan,
)
from syncope.ui.cli.commands.playlists import _playlists_list, _playlists_scan, _playlists_show
from syncope.ui.cli.commands.sync import _sync_apply, _sync_inspect, _sync_plan
from syncope.ui.cli.commands.tasks import _tasks_journal, _tasks_list, _tasks_show
from syncope.ui.cli.exit_codes import _exit_code
from syncope.ui.cli.parser import build_parser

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
    ("catalog", "omni-delete"): _delete_omni,
    ("catalog", "delete-device"): _delete_track_device,
    ("catalog", "delete-db"): _delete_db_track,
    ("playlists", "delete-device"): _delete_playlist_device,
    ("playlists", "delete-db"): _delete_db_playlist,
    ("deletion", "inspect"): _delete_inspect,
    ("deletion", "apply"): _delete_apply,
    ("deletion", "resume"): _delete_resume,
    ("delete", "omni"): _delete_omni,
    ("delete", "track-device"): _delete_track_device,
    ("delete", "playlist-device"): _delete_playlist_device,
    ("delete", "apply"): _delete_apply,
    ("delete", "resume"): _delete_resume,
    ("delete", "inspect"): _delete_inspect,
    ("delete", "db-track"): _delete_db_track,
    ("delete", "db-playlist"): _delete_db_playlist,
    ("matching", "run"): _matching_run,
    ("sync", "run"): _full_sync_run,
    ("catalog-sync", "plan"): _sync_plan,
    ("catalog-sync", "apply"): _sync_apply,
    ("catalog-sync", "inspect"): _sync_inspect,
    ("tasks", "list"): _tasks_list,
    ("tasks", "show"): _tasks_show,
    ("tasks", "journal"): _tasks_journal,
}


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
    elif args.command == "catalog" and getattr(args, "subcommand", None) == "sync":
        handler = _HANDLERS[("catalog-sync", args.action)]
    elif args.command == "sync":
        handler = _HANDLERS[("sync", args.action)]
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


__all__ = [
    "_exit_code",
    "build_parser",
    "main",
    "open_runtime",
]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
