"""Stable renderer facade re-exporting every public CLI rendering name."""

from __future__ import annotations

from syncope.ui.cli.render.catalog import format_catalog_progress, format_track, format_track_line
from syncope.ui.cli.render.common import (
    EXIT_BUSY,
    EXIT_CANCELLED,
    EXIT_FAILURE,
    EXIT_INVALID,
    EXIT_OK,
    EXIT_PARTIAL,
    _ts,
    dump_json,
    format_progress,
    scan_exit_code,
)
from syncope.ui.cli.render.deletion import (
    format_delete_db,
    format_deletion_artifact,
    format_deletion_result,
)
from syncope.ui.cli.render.devices import devices_json, format_device_card, format_device_line
from syncope.ui.cli.render.full_sync import (
    format_full_sync_plan,
    format_full_sync_result,
    full_sync_plan_json,
)
from syncope.ui.cli.render.matching import (
    format_matching_progress,
    format_matching_report,
    matching_report_json,
)
from syncope.ui.cli.render.playlist_sync import format_playlist_sync_apply, format_playlist_sync_plan
from syncope.ui.cli.render.playlists import format_playlist, format_playlist_line, format_playlist_progress
from syncope.ui.cli.render.sync import (
    _sync_scope,
    format_sync_apply,
    format_sync_inspect,
    format_sync_plan,
    format_sync_progress,
)
from syncope.ui.cli.render.tasks import events_json, format_event, format_task, format_task_line, task_json

__all__ = [
    "EXIT_BUSY",
    "EXIT_CANCELLED",
    "EXIT_FAILURE",
    "EXIT_INVALID",
    "EXIT_OK",
    "EXIT_PARTIAL",
    "_sync_scope",
    "_ts",
    "devices_json",
    "dump_json",
    "events_json",
    "format_catalog_progress",
    "format_delete_db",
    "format_deletion_artifact",
    "format_deletion_result",
    "format_device_card",
    "format_device_line",
    "format_event",
    "format_full_sync_plan",
    "format_full_sync_result",
    "format_matching_progress",
    "format_matching_report",
    "format_playlist",
    "format_playlist_line",
    "format_playlist_progress",
    "format_playlist_sync_apply",
    "format_playlist_sync_plan",
    "format_progress",
    "format_sync_apply",
    "format_sync_inspect",
    "format_sync_plan",
    "format_sync_progress",
    "format_task",
    "format_task_line",
    "format_track",
    "format_track_line",
    "full_sync_plan_json",
    "matching_report_json",
    "scan_exit_code",
    "task_json",
]
