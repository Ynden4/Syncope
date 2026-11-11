"""Explicit runtime for the `syncope` logger namespace.

The package manages only the `syncope` logger and its descendants. Importing
it changes no logging settings and starts no threads. A runtime is started
explicitly and closed explicitly::

    options = logging_options(config, base_dir)
    runtime = await start_logging(options, redacted_values=(token,))
    try:
        ...
    finally:
        await runtime.aclose()

An async context manager is available as well::

    async with await start_logging(options) as runtime:
        ...

Producers only enqueue records; a single worker thread formats, redacts and
writes them. When both outputs are disabled the runtime is silent: it keeps
the namespace isolated without a worker thread.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import threading
from collections.abc import Coroutine, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType, TracebackType
from typing import TYPE_CHECKING, Any

from syncope.exceptions import SyncopeBaseError
from syncope.logging._buffer import PriorityBuffer
from syncope.logging._diagnostics import Diagnostics
from syncope.logging._format import UtcFormatter
from syncope.logging._redaction import Redactor
from syncope.logging._sinks import LogSink, close_sinks_sync, make_sinks
from syncope.logging.errors import LoggingStartupError, LoggingStateError

if TYPE_CHECKING:
    from syncope.config.converters import LoggingOptions

LOGGER_NAME = "syncope"
QUEUE_CAPACITY = 10_000
WORKER_THREAD_NAME = "syncope-logging"

_STATE_LOCK = threading.Lock()
_ACTIVE: LoggingRuntime | None = None
_STARTING = False


@dataclass(frozen=True, slots=True)
class LoggingStats:
    """Immutable snapshot of loss and output-error counters."""

    dropped_by_level: Mapping[int, int]
    sink_errors: Mapping[str, int]
    format_errors: int = 0

    @property
    def dropped_total(self) -> int:
        """Total number of rejected or evicted records."""
        return sum(self.dropped_by_level.values())


class _Counters:
    """Thread-safe mutable counters exposed through immutable snapshots."""

    __slots__ = ("_format_errors", "_lock", "_sink_errors")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sink_errors: dict[str, int] = {}
        self._format_errors = 0

    def sink_error(self, name: str) -> None:
        with self._lock:
            self._sink_errors[name] = self._sink_errors.get(name, 0) + 1

    def format_error(self) -> None:
        with self._lock:
            self._format_errors += 1

    def snapshot(self, dropped: Mapping[int, int]) -> LoggingStats:
        with self._lock:
            sink_errors = dict(self._sink_errors)
            format_errors = self._format_errors
        return LoggingStats(
            dropped_by_level=MappingProxyType(dict(dropped)),
            sink_errors=MappingProxyType(sink_errors),
            format_errors=format_errors,
        )


class _FailureState:
    """Shared fatal-worker flag."""

    __slots__ = ("_failed", "_lock")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failed = False

    def fail(self) -> None:
        with self._lock:
            self._failed = True

    @property
    def failed(self) -> bool:
        with self._lock:
            return self._failed


def _copy_record(record: logging.LogRecord) -> logging.LogRecord:
    """Copy a record without changing the original and drop cached traceback text."""
    copied = copy.copy(record)
    copied.exc_text = None
    return copied


class _QueueHandler(logging.Handler):
    """Copy records into the shared buffer; never perform sink I/O.

    The standard logging machinery still creates the `LogRecord` on the
    producer thread; only formatting, redaction and sink writes move to the
    worker.
    """

    def __init__(self, buffer: PriorityBuffer, diagnostics: Diagnostics) -> None:
        super().__init__()
        self._buffer = buffer
        self._diagnostics = diagnostics

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._buffer.put(_copy_record(record))
        except Exception as exc:
            self._diagnostics.report("producer", f"failed to enqueue a log record: {type(exc).__name__}")


class _DiscardHandler(logging.Handler):
    """Swallow records in the silent mode without starting a worker."""

    def emit(self, record: logging.LogRecord) -> None:
        return None


class _LoggingWorker:
    """Single consumer thread that formats, redacts and writes records."""

    __slots__ = (
        "_buffer",
        "_counters",
        "_diagnostics",
        "_failure",
        "_formatter",
        "_redactor",
        "_reported_drops",
        "_sinks",
        "_thread",
    )

    def __init__(
        self,
        buffer: PriorityBuffer,
        formatter: UtcFormatter,
        redactor: Redactor,
        sinks: tuple[LogSink, ...],
        diagnostics: Diagnostics,
        counters: _Counters,
        failure: _FailureState,
    ) -> None:
        self._buffer = buffer
        self._formatter = formatter
        self._redactor = redactor
        self._sinks = sinks
        self._diagnostics = diagnostics
        self._counters = counters
        self._failure = failure
        self._reported_drops = 0
        self._thread = threading.Thread(target=self._run, name=WORKER_THREAD_NAME, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def join(self) -> None:
        self._thread.join()

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def _run(self) -> None:
        try:
            while True:
                record = self._buffer.get()
                if record is None:
                    return
                self._process(record)
        except BaseException as exc:
            self._failure.fail()
            self._diagnostics.report("worker", f"logging worker stopped unexpectedly: {type(exc).__name__}")
        finally:
            with contextlib.suppress(Exception):
                self._report_drops()
            self._buffer.close()

    def _process(self, record: logging.LogRecord) -> None:
        try:
            text = self._formatter.format(record)
            text = self._redactor.redact(text)
        except Exception as exc:
            self._counters.format_error()
            self._diagnostics.report("format", f"failed to format a log record: {type(exc).__name__}")
            return
        for sink in self._sinks:
            try:
                sink.write(text)
            except Exception as exc:
                self._counters.sink_error(sink.name)
                self._diagnostics.report(
                    f"sink:{sink.name}",
                    f"failed to write to {sink.name} output: {type(exc).__name__}",
                )
        self._report_drops()

    def _report_drops(self) -> None:
        total = self._buffer.dropped_total()
        pending = total - self._reported_drops
        if pending <= 0:
            return
        if self._diagnostics.report("overflow", f"queue overflow dropped {pending} log record(s)"):
            self._reported_drops = total


class LoggingRuntime:
    """Handle of one active logging runtime."""

    __slots__ = (
        "_buffer",
        "_close_lock",
        "_close_started",
        "_close_task",
        "_closed",
        "_counters",
        "_diagnostics",
        "_failure",
        "_handler",
        "_level",
        "_logger",
        "_previous_level",
        "_previous_propagate",
        "_sinks",
        "_worker",
    )

    def __init__(
        self,
        *,
        logger: logging.Logger,
        handler: logging.Handler,
        buffer: PriorityBuffer | None,
        worker: _LoggingWorker | None,
        sinks: tuple[LogSink, ...],
        counters: _Counters,
        diagnostics: Diagnostics,
        failure: _FailureState,
        level: int,
        previous_level: int,
        previous_propagate: bool,
    ) -> None:
        self._logger = logger
        self._handler = handler
        self._buffer = buffer
        self._worker = worker
        self._sinks = sinks
        self._counters = counters
        self._diagnostics = diagnostics
        self._failure = failure
        self._level = level
        self._previous_level = previous_level
        self._previous_propagate = previous_propagate
        self._close_lock = asyncio.Lock()
        self._close_started = False
        self._close_task: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def stats(self) -> LoggingStats:
        """Thread-safe immutable snapshot of loss and output-error counters."""
        dropped = self._buffer.dropped_snapshot() if self._buffer is not None else {}
        return self._counters.snapshot(dropped)

    @property
    def failed(self) -> bool:
        """Whether the worker stopped because of an unrecoverable error."""
        return self._failure.failed

    @property
    def closed(self) -> bool:
        """Whether the runtime has been fully closed."""
        return self._closed

    async def aclose(self) -> None:
        """Stop accepting records, drain the queue, close outputs and join the worker.

        A blocked system I/O call can delay shutdown indefinitely; the runtime
        does not kill worker threads.
        """
        async with self._close_lock:
            if self._close_started:
                await self._await_close_task()
                return
            self._close_started = True
            error: BaseException | None = None
            try:
                self._begin_close()
            except BaseException as exc:
                error = exc
            self._close_task = asyncio.create_task(asyncio.to_thread(self._finalize))
            await self._await_close_task()
            if error is not None:
                raise error

    async def __aenter__(self) -> LoggingRuntime:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    def __repr__(self) -> str:
        state = "closed" if self._closed else "active"
        return f"LoggingRuntime(state={state})"

    def _begin_close(self) -> None:
        try:
            self._logger.removeHandler(self._handler)
            if self._logger.level == self._level:
                self._logger.setLevel(self._previous_level)
            if not self._logger.propagate:
                self._logger.propagate = self._previous_propagate
        finally:
            with contextlib.suppress(Exception):
                self._handler.close()
            if self._buffer is not None:
                self._buffer.close()

    async def _await_close_task(self) -> None:
        task = self._close_task
        if task is None:
            return
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.shield(task)
            raise
        finally:
            self._closed = True

    def _finalize(self) -> None:
        global _ACTIVE
        try:
            if self._worker is not None and self._worker.is_alive():
                self._worker.join()
            for sink in self._sinks:
                try:
                    sink.flush()
                except Exception as exc:
                    self._record_sink_failure(sink.name, type(exc).__name__)
                try:
                    sink.close()
                except Exception as exc:
                    self._record_sink_failure(sink.name, type(exc).__name__)
        finally:
            with _STATE_LOCK:
                if _ACTIVE is self:
                    _ACTIVE = None

    def _record_sink_failure(self, name: str, error_type: str) -> None:
        self._counters.sink_error(name)
        self._diagnostics.report(f"sink:{name}", f"failed to close {name} output: {error_type}")


async def start_logging(
    options: LoggingOptions,
    *,
    redacted_values: Iterable[str] = (),
    queue_capacity: int = QUEUE_CAPACITY,
) -> LoggingRuntime:
    """Start the logging runtime for the `syncope` namespace.

    `redacted_values` are explicitly supplied non-empty secrets that must be
    replaced with `[REDACTED]` in every formatted output, including tracebacks.
    This is defence in depth, not secret discovery: callers must still avoid
    logging credentials and pairing codes. The runtime must be closed with
    `await runtime.aclose()`; applying a new configuration requires a full
    close and a new start.
    """
    global _ACTIVE, _STARTING

    if isinstance(queue_capacity, bool) or not isinstance(queue_capacity, int) or queue_capacity < 1:
        raise LoggingStartupError("queue_capacity must be a positive integer")
    level = _level_value(options.level)
    if options.max_bytes <= 0:
        raise LoggingStartupError("max_bytes must be positive")
    if options.backup_count < 0:
        raise LoggingStartupError("backup_count must not be negative")

    logger = logging.getLogger(LOGGER_NAME)
    with _STATE_LOCK:
        if _ACTIVE is not None or _STARTING:
            raise LoggingStateError("a logging runtime is already active")
        _STARTING = True

    redactor = Redactor(redacted_values)
    diagnostics = Diagnostics(redactor)
    counters = _Counters()
    failure = _FailureState()
    buffer: PriorityBuffer | None = None
    worker: _LoggingWorker | None = None
    sinks: tuple[LogSink, ...] = ()
    handler: logging.Handler | None = None
    previous_level = logger.level
    previous_propagate = logger.propagate
    published = False
    try:
        if list(logger.handlers):
            raise LoggingStartupError(f"logger {LOGGER_NAME!r} already has handlers")
        if options.console or options.file is not None:
            buffer = PriorityBuffer(queue_capacity)
            sinks = await _open_sinks(options, counters, diagnostics)
            worker = _LoggingWorker(buffer, UtcFormatter(), redactor, sinks, diagnostics, counters, failure)
            worker.start()
            handler = _QueueHandler(buffer, diagnostics)
        else:
            handler = _DiscardHandler()
        handler.setLevel(level)
        with _STATE_LOCK:
            if list(logger.handlers):
                raise LoggingStartupError(f"logger {LOGGER_NAME!r} already has handlers")
        logger.addHandler(handler)
        published = True
        logger.setLevel(level)
        logger.propagate = False
        runtime = LoggingRuntime(
            logger=logger,
            handler=handler,
            buffer=buffer,
            worker=worker,
            sinks=sinks,
            counters=counters,
            diagnostics=diagnostics,
            failure=failure,
            level=level,
            previous_level=previous_level,
            previous_propagate=previous_propagate,
        )
        with _STATE_LOCK:
            _ACTIVE = runtime
            _STARTING = False
        return runtime
    except BaseException as exc:
        cleanup = _cleanup_start(
            logger,
            handler,
            published,
            previous_level,
            previous_propagate,
            buffer,
            worker,
            sinks,
        )
        try:
            await _run_cleanup(cleanup)
        finally:
            with _STATE_LOCK:
                _STARTING = False
        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit, SyncopeBaseError)):
            raise
        raise LoggingStartupError(f"failed to start logging: {type(exc).__name__}") from exc


def _level_value(level: object) -> int:
    if isinstance(level, bool) or not isinstance(level, int) or level < 0:
        raise LoggingStartupError("logging level must be a non-negative integer")
    return level


async def _open_sinks(options: LoggingOptions, counters: _Counters, diagnostics: Diagnostics) -> tuple[LogSink, ...]:
    def on_error(name: str, error_type: str) -> None:
        counters.sink_error(name)
        diagnostics.report(f"sink:{name}", f"failed to write to {name} output: {error_type}")

    kwargs: dict[str, Any] = {
        "console": options.console,
        "file": options.file,
        "max_bytes": options.max_bytes,
        "backup_count": options.backup_count,
        "on_error": on_error,
    }
    if options.file is None:
        return _make_sinks(**kwargs)
    task = asyncio.create_task(asyncio.to_thread(_make_sinks, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            sinks = await asyncio.shield(task)
        except BaseException:
            pass
        else:
            await _run_cleanup(asyncio.to_thread(close_sinks_sync, sinks))
        raise


def _make_sinks(**kwargs: Any) -> tuple[LogSink, ...]:
    return make_sinks(**kwargs)


async def _run_cleanup(cleanup: Coroutine[Any, Any, None]) -> None:
    task = asyncio.create_task(cleanup)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.shield(task)
        raise


async def _cleanup_start(
    logger: logging.Logger,
    handler: logging.Handler | None,
    published: bool,
    previous_level: int,
    previous_propagate: bool,
    buffer: PriorityBuffer | None,
    worker: _LoggingWorker | None,
    sinks: tuple[LogSink, ...],
) -> None:
    try:
        if published and handler is not None:
            logger.removeHandler(handler)
            logger.setLevel(previous_level)
            logger.propagate = previous_propagate
    except Exception:
        pass
    if buffer is not None:
        buffer.close()
    if worker is not None and worker.is_alive():
        with contextlib.suppress(Exception):
            await asyncio.to_thread(worker.join)
    if handler is not None:
        with contextlib.suppress(Exception):
            handler.close()
    with contextlib.suppress(Exception):
        await asyncio.to_thread(close_sinks_sync, sinks)


def _active_runtime() -> LoggingRuntime | None:
    with _STATE_LOCK:
        return _ACTIVE


def _reset_state() -> None:
    """Reset module state; used by test fixtures after a failed shutdown."""
    global _ACTIVE, _STARTING
    with _STATE_LOCK:
        _ACTIVE = None
        _STARTING = False


__all__ = [
    "LOGGER_NAME",
    "QUEUE_CAPACITY",
    "WORKER_THREAD_NAME",
    "LoggingRuntime",
    "LoggingStats",
    "start_logging",
]
