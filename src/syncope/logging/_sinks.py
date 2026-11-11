"""Output sinks used by the logging worker."""

from __future__ import annotations

import contextlib
import logging
import logging.handlers
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Protocol

CONSOLE_SINK = "console"
FILE_SINK = "file"

type SinkErrorCallback = Callable[[str, str], None]


class LogSink(Protocol):
    """A destination for already formatted and redacted text."""

    name: str

    def write(self, text: str) -> None:
        """Write one formatted record."""

    def flush(self) -> None:
        """Flush buffered output."""

    def close(self) -> None:
        """Release the underlying resource."""


class ConsoleSink:
    """Write records to the current standard error stream."""

    name = CONSOLE_SINK

    def write(self, text: str) -> None:
        stream = sys.stderr
        if stream is None:
            raise OSError("stderr is not available")
        stream.write(text + "\n")
        stream.flush()

    def flush(self) -> None:
        stream = sys.stderr
        if stream is not None:
            stream.flush()

    def close(self) -> None:
        """Nothing to release; stderr belongs to the process."""


class FileSink(logging.handlers.RotatingFileHandler):
    """UTF-8 append-only rotating file sink.

    `backup_count=0` disables rotation, so the file can grow without bound.
    """

    name = FILE_SINK

    def __init__(
        self,
        path: Path,
        *,
        max_bytes: int,
        backup_count: int,
        on_error: SinkErrorCallback,
    ) -> None:
        self._sink_error = on_error
        super().__init__(
            str(path),
            mode="a",
            maxBytes=max_bytes if backup_count > 0 else 0,
            backupCount=backup_count,
            encoding="utf-8",
            delay=False,
        )
        self.setFormatter(logging.Formatter("%(message)s"))

    def write(self, text: str) -> None:
        record = logging.LogRecord(
            name="syncope",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg=text,
            args=(),
            exc_info=None,
        )
        self.emit(record)

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802
        error = sys.exc_info()[1]
        self._sink_error(FILE_SINK, type(error).__name__ if error is not None else "unknown")


def make_sinks(
    *,
    console: bool,
    file: Path | None,
    max_bytes: int,
    backup_count: int,
    on_error: SinkErrorCallback,
) -> tuple[LogSink, ...]:
    """Create enabled sinks, closing partial resources when setup fails."""
    sinks: list[LogSink] = []
    try:
        if console:
            sinks.append(ConsoleSink())
        if file is not None:
            file.parent.mkdir(parents=True, exist_ok=True)
            sinks.append(FileSink(file, max_bytes=max_bytes, backup_count=backup_count, on_error=on_error))
    except BaseException:
        close_sinks_sync(sinks)
        raise
    return tuple(sinks)


def close_sinks_sync(sinks: Iterable[LogSink]) -> None:
    """Close every sink, ignoring individual failures."""
    for sink in sinks:
        with contextlib.suppress(Exception):
            sink.close()


__all__ = [
    "CONSOLE_SINK",
    "FILE_SINK",
    "ConsoleSink",
    "FileSink",
    "LogSink",
    "SinkErrorCallback",
    "close_sinks_sync",
    "make_sinks",
]
