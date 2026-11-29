"""Shared plain-text and JSON rendering primitives for the CLI.

Technical English messages only; Fluent localization is outside this slice.
All dynamic text is escaped so control characters cannot spoof the terminal.
JSON mode writes exactly one document to stdout; progress and logs go to stderr.
"""

from __future__ import annotations

import json
from typing import Any

from syncope.application.dto.tasks import TaskProgress, TaskRecord, TaskState, escape_control

EXIT_OK = 0
EXIT_INVALID = 2
EXIT_PARTIAL = 3
EXIT_FAILURE = 4
EXIT_BUSY = 5
EXIT_CANCELLED = 130


def dump_json(value: Any) -> str:
    """One stable JSON document."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _ts(value: object) -> str:
    return "-" if value is None else str(value)


def format_progress(task_id: str, progress: TaskProgress) -> str:
    """Monotonic counters without an invented percentage."""
    if progress.path:
        suffix = f" path={escape_control(progress.path)}"
    elif progress.root:
        suffix = f" root={escape_control(progress.root)}"
    else:
        suffix = ""
    return f"[{task_id}] directories={progress.directories} files={progress.files} issues={progress.issues}{suffix}"


def scan_exit_code(record: TaskRecord) -> int:
    """Map a terminal scan state to the documented exit code."""
    if record.state is TaskState.SUCCEEDED:
        return EXIT_OK if record.complete else EXIT_PARTIAL
    if record.state is TaskState.CANCELLED:
        return EXIT_CANCELLED
    return EXIT_FAILURE


__all__ = [
    "EXIT_BUSY",
    "EXIT_CANCELLED",
    "EXIT_FAILURE",
    "EXIT_INVALID",
    "EXIT_OK",
    "EXIT_PARTIAL",
    "_ts",
    "dump_json",
    "format_progress",
    "scan_exit_code",
]
