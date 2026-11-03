"""Async coordination for blocking filesystem work."""

from __future__ import annotations

import asyncio
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor


async def shutdown_executor(executor: ThreadPoolExecutor, *, suppress_errors: bool = False) -> None:
    """Shut an executor down without letting cancellation abandon its threads.

    A cancellation that arrives while the executor is draining is remembered and
    raised again after the worker threads have finished. A cleanup failure is
    suppressed when the caller already has a primary error, so it cannot replace
    the original failure.
    """
    task = asyncio.create_task(asyncio.to_thread(executor.shutdown, wait=True, cancel_futures=True))
    cancelled = False
    error: BaseException | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except BaseException as caught:
            error = caught
            break
    if task.done():
        try:
            task.result()
        except asyncio.CancelledError:
            cancelled = True
        except BaseException as caught:
            if error is None:
                error = caught
    if cancelled:
        raise asyncio.CancelledError
    if error is not None and not suppress_errors:
        raise error


async def run_blocking[T](
    operation: Callable[[threading.Event], T],
    *,
    stop: threading.Event | None = None,
) -> T:
    """Run one blocking operation in a dedicated thread with cooperative cancellation.

    Callers that already own a stop event (for example to share it with a
    progress relay) pass it explicitly; otherwise a private event is created.
    """
    event = threading.Event() if stop is None else stop
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="syncope-fs-op")
    try:
        future = executor.submit(operation, event)
    except BaseException:
        await shutdown_executor(executor, suppress_errors=True)
        raise
    try:
        return await asyncio.wrap_future(future)
    finally:
        event.set()
        await shutdown_executor(executor, suppress_errors=sys.exc_info()[0] is not None)
