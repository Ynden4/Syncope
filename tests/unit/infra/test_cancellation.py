"""Deterministic cancellation and stop-signal tests for scan infrastructure."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from syncope.domain.devices.scan import ScanProgress
from syncope.infra._progress import ProgressRelay
from syncope.infra.fs._runtime import run_blocking, shutdown_executor


def test_close_restores_caller_cancellation_after_callback_finishes() -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def callback(progress: ScanProgress) -> None:
            started.set()
            await release.wait()

        relay = ProgressRelay(callback, threading.Event(), 0.0)
        relay.record_file("root", "path")
        await started.wait()
        task = asyncio.create_task(relay.close())
        await asyncio.sleep(0)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


def test_callback_failure_sets_stop_and_is_raised_by_close() -> None:
    async def scenario() -> None:
        stop = threading.Event()

        async def callback(progress: ScanProgress) -> None:
            raise RuntimeError("callback failed")

        relay = ProgressRelay(callback, stop, 0.0)
        relay.record_file("root", "path")
        with pytest.raises(RuntimeError, match="callback failed"):
            await relay.close()
        assert stop.is_set()

    asyncio.run(scenario())


def test_abort_restores_caller_cancellation() -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def callback(progress: ScanProgress) -> None:
            started.set()
            await release.wait()

        relay = ProgressRelay(callback, threading.Event(), 0.0)
        relay.record_file("root", "path")
        await started.wait()
        task = asyncio.create_task(relay.abort())
        await asyncio.sleep(0)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


def test_shutdown_executor_waits_and_re_raises_cancellation() -> None:
    async def scenario() -> None:
        release = threading.Event()
        executor = ThreadPoolExecutor(max_workers=1)
        future = executor.submit(release.wait)
        task = asyncio.create_task(shutdown_executor(executor))
        await asyncio.sleep(0)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert future.done()

    asyncio.run(scenario())


def test_run_blocking_uses_the_provided_stop_event() -> None:
    async def scenario() -> None:
        stop = threading.Event()
        observed: list[threading.Event] = []

        def operation(event: threading.Event) -> int:
            observed.append(event)
            return 7

        assert await run_blocking(operation, stop=stop) == 7
        assert observed == [stop]

    asyncio.run(scenario())
