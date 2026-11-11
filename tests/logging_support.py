"""Helpers shared by logging unit and integration tests."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from syncope.config.converters import LoggingOptions


def make_options(tmp_path: Path, **overrides: Any) -> LoggingOptions:
    """Build runtime options for a temporary log file."""
    values: dict[str, Any] = {
        "level": logging.DEBUG,
        "file": tmp_path / "syncope.log",
        "max_bytes": 1_000_000,
        "backup_count": 1,
        "console": False,
    }
    values.update(overrides)
    return LoggingOptions(**values)


def wait_until(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    """Wait for a thread-visible state change without measuring performance."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.001)
    raise AssertionError("condition was not met in time")
