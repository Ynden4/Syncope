"""Shared helpers of the built-in indexed rules."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

CHECK_CHUNK = 256


async def yield_to_loop(checks: int, is_stopping: Callable[[], bool]) -> bool:
    """Yield to the event loop every bounded chunk and report cancellation."""
    if checks % CHECK_CHUNK:
        return True
    if is_stopping():
        return False
    await asyncio.sleep(0)
    return not is_stopping()


__all__ = ["CHECK_CHUNK", "yield_to_loop"]
