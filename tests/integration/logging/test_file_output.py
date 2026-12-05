"""File sink, rotation, failure isolation and shutdown behavior."""

import asyncio
import logging
import threading
from pathlib import Path

import pytest

import syncope.logging._runtime as runtime_module
from logging_support import make_options
from syncope.logging import WORKER_THREAD_NAME, start_logging
from syncope.logging.errors import LoggingStartupError


def logger() -> logging.Logger:
    return logging.getLogger("syncope.test")


class CollectingSink:
    name = "collecting"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.lines: list[str] = []

    def write(self, text: str) -> None:
        with self._lock:
            self.lines.append(text)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None

    def snapshot(self) -> list[str]:
        with self._lock:
            return list(self.lines)


class FailingSink:
    name = "failing"

    def write(self, text: str) -> None:
        raise OSError("sink is broken")

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None


async def test_creates_parent_directories_and_appends_across_runs(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "deep" / "app.log"
    first = await start_logging(make_options(tmp_path, file=path))
    try:
        logger().warning("first-run")
    finally:
        await first.aclose()

    second = await start_logging(make_options(tmp_path, file=path))
    try:
        logger().warning("second-run")
    finally:
        await second.aclose()

    assert path.parent.is_dir()
    text = path.read_text(encoding="utf-8")
    assert text.index("first-run") < text.index("second-run")


async def test_size_rotation_keeps_the_configured_number_of_backups(tmp_path: Path) -> None:
    path = tmp_path / "app.log"
    runtime = await start_logging(make_options(tmp_path, file=path, max_bytes=200, backup_count=2))
    try:
        for index in range(40):
            logger().info("rotation-message-%02d-%s", index, "x" * 40)
    finally:
        await runtime.aclose()

    names = {item.name for item in tmp_path.iterdir()}
    assert "app.log.1" in names
    assert "app.log.2" in names
    assert "app.log.3" not in names
    assert path.stat().st_size > 0


async def test_backup_count_zero_disables_rotation(tmp_path: Path) -> None:
    path = tmp_path / "app.log"
    runtime = await start_logging(make_options(tmp_path, file=path, max_bytes=80, backup_count=0))
    try:
        for index in range(20):
            logger().info("no-rotation-%02d-%s", index, "y" * 40)
    finally:
        await runtime.aclose()

    assert not (tmp_path / "app.log.1").exists()
    assert path.stat().st_size > 80


async def test_unavailable_file_raises_and_rolls_back_everything(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    bad_options = make_options(tmp_path, file=blocker / "app.log")

    with pytest.raises(LoggingStartupError):
        await start_logging(bad_options)

    namespace = logging.getLogger("syncope")
    assert namespace.handlers == []
    assert namespace.propagate is True
    assert not any(thread.name == WORKER_THREAD_NAME for thread in threading.enumerate())

    runtime = await start_logging(make_options(tmp_path, file=tmp_path / "good.log"))
    await runtime.aclose()


async def test_shutdown_drains_accepted_records_and_releases_files(tmp_path: Path) -> None:
    path = tmp_path / "app.log"
    runtime = await start_logging(make_options(tmp_path, file=path))
    try:
        for index in range(500):
            logger().info("drained-%03d", index)
    finally:
        await runtime.aclose()

    text = path.read_text(encoding="utf-8")
    assert sum(1 for line in text.splitlines() if "drained-" in line) == 500
    assert not any(thread.name == WORKER_THREAD_NAME for thread in threading.enumerate())

    moved = path.with_suffix(".moved")
    path.replace(moved)
    assert moved.is_file()


async def test_a_failing_sink_does_not_prevent_the_other_sink(tmp_path: Path, monkeypatch) -> None:
    collecting = CollectingSink()
    original = runtime_module._make_sinks
    monkeypatch.setattr(runtime_module, "_make_sinks", lambda **kwargs: (FailingSink(), collecting))
    try:
        runtime = await start_logging(make_options(tmp_path, file=None, console=True))
        try:
            logger().warning("still-delivered")
        finally:
            await runtime.aclose()
    finally:
        runtime_module._make_sinks = original

    assert any("still-delivered" in line for line in collecting.snapshot())
    assert runtime.stats.sink_errors["failing"] == 1


async def test_blocked_sink_does_not_block_the_event_loop_or_close(tmp_path: Path, monkeypatch) -> None:
    class BlockingSink(CollectingSink):
        name = "blocking"

        def __init__(self) -> None:
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()

        def write(self, text: str) -> None:
            self.entered.set()
            self.release.wait(timeout=5)
            super().write(text)

    sink = BlockingSink()
    original = runtime_module._make_sinks
    monkeypatch.setattr(runtime_module, "_make_sinks", lambda **kwargs: (sink,))
    try:
        runtime = await start_logging(make_options(tmp_path, file=None, console=True))
        try:
            logger().warning("blocked-message")
            await asyncio.to_thread(sink.entered.wait, 5)

            tick = asyncio.Event()
            asyncio.get_running_loop().call_soon(tick.set)
            await asyncio.wait_for(tick.wait(), timeout=1)

            closing = asyncio.create_task(runtime.aclose())
            tick = asyncio.Event()
            asyncio.get_running_loop().call_soon(tick.set)
            await asyncio.wait_for(tick.wait(), timeout=1)
            assert not closing.done()

            sink.release.set()
            await asyncio.wait_for(closing, timeout=5)
        finally:
            sink.release.set()
            await runtime.aclose()
    finally:
        runtime_module._make_sinks = original

    assert any("blocked-message" in line for line in sink.snapshot())


async def test_cancelled_close_still_cleans_up_and_propagates_cancellation(tmp_path: Path, monkeypatch) -> None:
    class BlockingSink(CollectingSink):
        name = "blocking"

        def __init__(self) -> None:
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()

        def write(self, text: str) -> None:
            self.entered.set()
            self.release.wait(timeout=5)
            super().write(text)

    sink = BlockingSink()
    original = runtime_module._make_sinks
    monkeypatch.setattr(runtime_module, "_make_sinks", lambda **kwargs: (sink,))
    try:
        runtime = await start_logging(make_options(tmp_path, file=None, console=True))
        logger().warning("cancelled-close")
        await asyncio.to_thread(sink.entered.wait, 5)

        closing = asyncio.create_task(runtime.aclose())
        tick = asyncio.Event()
        asyncio.get_running_loop().call_soon(tick.set)
        await asyncio.wait_for(tick.wait(), timeout=1)
        closing.cancel()
        sink.release.set()

        with pytest.raises(asyncio.CancelledError):
            await closing
        assert runtime.closed
        assert logging.getLogger("syncope").handlers == []
    finally:
        sink.release.set()
        runtime_module._make_sinks = original


async def test_critical_producer_waits_without_hanging_the_event_loop(tmp_path: Path, monkeypatch) -> None:
    class BlockingSink(CollectingSink):
        name = "blocking"

        def __init__(self) -> None:
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()

        def write(self, text: str) -> None:
            self.entered.set()
            self.release.wait(timeout=5)
            super().write(text)

    sink = BlockingSink()
    original = runtime_module._make_sinks
    monkeypatch.setattr(runtime_module, "_make_sinks", lambda **kwargs: (sink,))
    try:
        runtime = await start_logging(
            make_options(tmp_path, file=None, console=True),
            queue_capacity=1,
        )
        done = threading.Event()
        try:
            logger().critical("critical-1")
            await asyncio.to_thread(sink.entered.wait, 5)
            logger().critical("critical-2")

            producer = threading.Thread(target=lambda: (logger().critical("critical-3"), done.set()), daemon=True)
            producer.start()

            tick = asyncio.Event()
            asyncio.get_running_loop().call_soon(tick.set)
            await asyncio.wait_for(tick.wait(), timeout=1)

            sink.release.set()
            assert await asyncio.to_thread(done.wait, 5)
            producer.join(5)
            assert not producer.is_alive()
        finally:
            sink.release.set()
            await runtime.aclose()
    finally:
        runtime_module._make_sinks = original

    lines = sink.snapshot()
    assert any("critical-1" in line for line in lines)
    assert any("critical-2" in line for line in lines)
    assert any("critical-3" in line for line in lines)
