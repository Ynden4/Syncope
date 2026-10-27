"""Async coordination for blocking filesystem work."""

from __future__ import annotations

import asyncio
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor


async def shutdown_executor(executor: ThreadPoolExecutor, *, suppress_errors: bool = False) -> None:
    """Shut an executor down without letting cancellation abandon its threads."""
    task = asyncio.create_task(asyncio.to_thread(executor.shutdown, wait=True, cancel_futures=True))
    try:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        task.result()
    except BaseException:
        if not suppress_errors:
            raise


async def run_blocking[T](operation: Callable[[threading.Event], T]) -> T:
    """Run one blocking operation in a dedicated thread with cooperative cancellation."""
    stop = threading.Event()
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="syncope-fs-op")
    try:
        future = executor.submit(operation, stop)
    except BaseException:
        await shutdown_executor(executor, suppress_errors=True)
        raise
    try:
        return await asyncio.wrap_future(future)
    finally:
        stop.set()
        await shutdown_executor(executor, suppress_errors=sys.exc_info()[0] is not None)
