"""Public logging runtime API, isolation and lifecycle."""

import asyncio
import logging
import re
import subprocess
import sys
import threading

import pytest

from logging_support import make_options, wait_until
from syncope.config.converters import LoggingOptions
from syncope.logging import WORKER_THREAD_NAME, LoggingRuntime, start_logging
from syncope.logging._redaction import REDACTED
from syncope.logging.errors import LoggingStartupError, LoggingStateError

TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z ")


def _logger() -> logging.Logger:
    return logging.getLogger("syncope.test")


def test_import_has_no_logging_side_effects() -> None:
    code = (
        "import logging, threading\n"
        "logger = logging.getLogger('syncope')\n"
        "before = (logger.level, logger.propagate, len(logger.handlers), threading.active_count())\n"
        "import syncope.logging\n"
        "after = (logger.level, logger.propagate, len(logger.handlers), threading.active_count())\n"
        "assert before == after, (before, after)\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, capture_output=True, text=True)


async def test_level_filtering_includes_descendants_with_explicit_levels(tmp_path) -> None:
    path = tmp_path / "app.log"
    runtime = await start_logging(make_options(tmp_path, file=path, level=logging.WARNING))
    try:
        logger = _logger()
        logger.debug("hidden-debug")
        logger.info("hidden-info")
        logger.warning("visible-warning")
        logger.error("visible-error")
        child = logging.getLogger("syncope.test.child")
        child.setLevel(logging.DEBUG)
        try:
            child.debug("hidden-child-debug")
        finally:
            child.setLevel(logging.NOTSET)
    finally:
        await runtime.aclose()

    text = path.read_text(encoding="utf-8")
    assert "visible-warning" in text
    assert "visible-error" in text
    assert "hidden-debug" not in text
    assert "hidden-info" not in text
    assert "hidden-child-debug" not in text


async def test_utc_unicode_and_single_traceback(tmp_path) -> None:
    path = tmp_path / "app.log"
    runtime = await start_logging(make_options(tmp_path, file=path, level=logging.DEBUG))
    try:
        _logger().warning("Привет, мир ✓")
        try:
            raise ValueError("boom")
        except ValueError:
            _logger().exception("failed")
    finally:
        await runtime.aclose()

    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert TIMESTAMP.match(lines[0])
    assert " WARNING syncope.test Привет, мир ✓" in lines[0]
    assert "Traceback (most recent call last)" in text
    assert text.count("Traceback (most recent call last)") == 1
    assert "ValueError: boom" in text


async def test_redaction_covers_message_args_and_traceback(tmp_path) -> None:
    path = tmp_path / "app.log"
    runtime = await start_logging(
        make_options(tmp_path, file=path),
        redacted_values=("secret-token", "pairing-code"),
    )
    try:
        _logger().info("token=%s code=%s", "secret-token", "pairing-code")
        try:
            raise ValueError("secret-token")
        except ValueError:
            _logger().exception("failed with pairing-code")
    finally:
        await runtime.aclose()

    text = path.read_text(encoding="utf-8")
    assert "secret-token" not in text
    assert "pairing-code" not in text
    assert text.count(REDACTED) >= 4


async def test_file_null_writes_to_stderr(tmp_path, capsys) -> None:
    runtime = await start_logging(make_options(tmp_path, file=None, console=True))
    try:
        _logger().warning("console-only")
    finally:
        await runtime.aclose()

    assert "console-only" in capsys.readouterr().err


async def test_console_false_writes_only_to_file(tmp_path, capsys) -> None:
    path = tmp_path / "app.log"
    runtime = await start_logging(make_options(tmp_path, file=path, console=False))
    try:
        _logger().warning("file-only")
    finally:
        await runtime.aclose()

    assert "file-only" in path.read_text(encoding="utf-8")
    assert "file-only" not in capsys.readouterr().err


async def test_both_outputs_disabled_is_silent_and_has_no_worker(tmp_path, capsys) -> None:
    runtime = await start_logging(make_options(tmp_path, file=None, console=False))
    try:
        _logger().critical("nowhere")
        assert not any(thread.name == WORKER_THREAD_NAME for thread in threading.enumerate())
        assert runtime.stats.dropped_total == 0
    finally:
        await runtime.aclose()

    assert capsys.readouterr().err == ""


async def test_root_and_alembic_loggers_are_untouched(tmp_path) -> None:
    root = logging.getLogger()
    alembic = logging.getLogger("alembic")
    root_state = (root.level, root.disabled, list(root.handlers))
    alembic_state = (alembic.level, alembic.propagate, alembic.disabled, list(alembic.handlers))
    root_records: list[logging.LogRecord] = []

    class Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            root_records.append(record)

    collector = Collector()
    root.addHandler(collector)
    try:
        runtime = await start_logging(make_options(tmp_path))
        try:
            _logger().error("isolated")
        finally:
            await runtime.aclose()
    finally:
        root.removeHandler(collector)

    assert root_records == []
    assert (root.level, root.disabled, list(root.handlers)) == root_state
    assert (alembic.level, alembic.propagate, alembic.disabled, list(alembic.handlers)) == alembic_state


async def test_existing_handler_on_namespace_is_a_startup_error(tmp_path) -> None:
    logger = logging.getLogger("syncope")
    foreign = logging.NullHandler()
    logger.addHandler(foreign)
    try:
        with pytest.raises(LoggingStartupError):
            await start_logging(make_options(tmp_path))
        assert logger.handlers == [foreign]
    finally:
        logger.removeHandler(foreign)

    runtime = await start_logging(make_options(tmp_path))
    await runtime.aclose()


async def test_repeated_start_is_rejected_and_restart_after_close_works(tmp_path) -> None:
    options = make_options(tmp_path)
    runtime = await start_logging(options)
    try:
        with pytest.raises(LoggingStateError):
            await start_logging(options)
    finally:
        await runtime.aclose()

    second = await start_logging(options)
    await second.aclose()


async def test_close_restores_namespace_and_does_not_overwrite_foreign_changes(tmp_path) -> None:
    logger = logging.getLogger("syncope")
    previous_level = logger.level
    previous_propagate = logger.propagate
    runtime = await start_logging(make_options(tmp_path, level=logging.INFO))
    try:
        assert logger.level == logging.INFO
        assert logger.propagate is False
    finally:
        await runtime.aclose()
    assert logger.level == previous_level
    assert logger.propagate is previous_propagate
    assert logger.handlers == []

    runtime = await start_logging(make_options(tmp_path, level=logging.INFO))
    logger.setLevel(logging.DEBUG)
    logger.propagate = True
    await runtime.aclose()
    assert logger.level == logging.DEBUG
    assert logger.propagate is True


async def test_close_is_idempotent_and_stats_stay_readable(tmp_path) -> None:
    runtime = await start_logging(make_options(tmp_path))
    await runtime.aclose()
    await runtime.aclose()
    assert runtime.closed
    assert runtime.stats.dropped_total == 0
    assert repr(runtime) == "LoggingRuntime(state=closed)"


async def test_async_context_manager_closes_runtime(tmp_path) -> None:
    runtime = await start_logging(make_options(tmp_path))
    async with runtime as entered:
        assert isinstance(entered, LoggingRuntime)
        assert not entered.closed
    assert runtime.closed


async def test_invalid_options_are_rejected_before_resources_are_created(tmp_path) -> None:
    with pytest.raises(LoggingStartupError):
        await start_logging(LoggingOptions(level=logging.INFO, file=None, max_bytes=0, backup_count=0, console=True))
    with pytest.raises(LoggingStartupError):
        await start_logging(LoggingOptions(level=logging.INFO, file=None, max_bytes=1, backup_count=-1, console=True))
    with pytest.raises(LoggingStartupError):
        await start_logging(make_options(tmp_path), queue_capacity=0)

    runtime = await start_logging(make_options(tmp_path))
    await runtime.aclose()


async def test_queue_overflow_is_counted(tmp_path) -> None:
    class BlockingSink:
        name = "blocking"

        def __init__(self) -> None:
            self.entered = threading.Event()
            self.release = threading.Event()

        def write(self, text: str) -> None:
            self.entered.set()
            self.release.wait(timeout=5)

        def flush(self) -> None:
            return None

        def close(self) -> None:
            return None

    sink = BlockingSink()
    import syncope.logging._runtime as runtime_module

    original = runtime_module._make_sinks
    runtime_module._make_sinks = lambda **kwargs: (sink,)
    try:
        runtime = await start_logging(make_options(tmp_path, file=None, console=True), queue_capacity=2)
        try:
            _logger().error("first")
            await asyncio.to_thread(sink.entered.wait, 5)
            _logger().error("second")
            _logger().error("third")
            _logger().error("fourth")
            assert runtime.stats.dropped_by_level.get(logging.ERROR, 0) >= 1
        finally:
            sink.release.set()
            await runtime.aclose()
    finally:
        runtime_module._make_sinks = original


async def test_cancelled_start_closes_partially_created_resources(tmp_path) -> None:
    class SlowSink:
        name = "slow"

        def __init__(self) -> None:
            self.entered = threading.Event()
            self.release = threading.Event()
            self.closed = threading.Event()

        def write(self, text: str) -> None:
            return None

        def flush(self) -> None:
            return None

        def close(self) -> None:
            self.closed.set()

    sink = SlowSink()

    def slow_make_sinks(**kwargs) -> tuple[SlowSink, ...]:
        sink.entered.set()
        sink.release.wait(timeout=5)
        return (sink,)

    import syncope.logging._runtime as runtime_module

    original = runtime_module._make_sinks
    runtime_module._make_sinks = slow_make_sinks
    try:
        task = asyncio.create_task(start_logging(make_options(tmp_path, file=tmp_path / "app.log")))
        await asyncio.to_thread(sink.entered.wait, 5)
        task.cancel()
        sink.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        runtime_module._make_sinks = original

    assert sink.closed.is_set()
    assert logging.getLogger("syncope").handlers == []
    assert not any(thread.name == WORKER_THREAD_NAME for thread in threading.enumerate())
    assert runtime_module._active_runtime() is None


async def test_fatal_worker_failure_marks_runtime_and_unblocks_producers(tmp_path) -> None:
    class FatalSink:
        name = "fatal"

        def __init__(self) -> None:
            self.entered = threading.Event()
            self.release = threading.Event()

        def write(self, text: str) -> None:
            self.entered.set()
            self.release.wait(timeout=5)
            raise SystemExit(1)

        def flush(self) -> None:
            return None

        def close(self) -> None:
            return None

    sink = FatalSink()
    import syncope.logging._runtime as runtime_module

    original = runtime_module._make_sinks
    runtime_module._make_sinks = lambda **kwargs: (sink,)
    try:
        runtime = await start_logging(make_options(tmp_path, file=None, console=True), queue_capacity=1)
        done = threading.Event()
        try:
            _logger().critical("critical-1")
            await asyncio.to_thread(sink.entered.wait, 5)
            _logger().critical("critical-2")

            producer = threading.Thread(target=lambda: (_logger().critical("critical-3"), done.set()), daemon=True)
            producer.start()
            wait_until(lambda: runtime._buffer is not None and runtime._buffer.waiting == 1)

            sink.release.set()
            assert await asyncio.to_thread(done.wait, 5)
            producer.join(5)
            assert not producer.is_alive()

            await runtime.aclose()
            assert runtime.failed
            assert runtime.stats.dropped_by_level.get(logging.CRITICAL, 0) >= 1
        finally:
            sink.release.set()
            await runtime.aclose()
    finally:
        runtime_module._make_sinks = original
