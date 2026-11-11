"""Shared fixtures for the whole test suite."""

import contextlib
import logging
from collections.abc import AsyncIterator

import pytest

from syncope.logging import _runtime


def _restore_handlers(logger: logging.Logger, saved: list[logging.Handler]) -> None:
    for handler in list(logger.handlers):
        if handler not in saved:
            logger.removeHandler(handler)
            with contextlib.suppress(Exception):
                handler.close()
    for handler in saved:
        if handler not in logger.handlers:
            logger.addHandler(handler)


@pytest.fixture
async def isolate_logging() -> AsyncIterator[None]:
    """Restore global logging state and close any runtime left by a test."""
    syncope = logging.getLogger("syncope")
    root = logging.getLogger()
    alembic = logging.getLogger("alembic")
    saved_syncope = (syncope.level, syncope.propagate, list(syncope.handlers))
    saved_root = (root.level, root.disabled, list(root.handlers))
    saved_alembic = (alembic.level, alembic.propagate, alembic.disabled, list(alembic.handlers))
    yield
    active = _runtime._active_runtime()
    if active is not None:
        await active.aclose()
    _runtime._reset_state()
    _restore_handlers(syncope, saved_syncope[2])
    syncope.setLevel(saved_syncope[0])
    syncope.propagate = saved_syncope[1]
    _restore_handlers(root, saved_root[2])
    root.setLevel(saved_root[0])
    root.disabled = saved_root[1]
    _restore_handlers(alembic, saved_alembic[3])
    alembic.setLevel(saved_alembic[0])
    alembic.propagate = saved_alembic[1]
    alembic.disabled = saved_alembic[2]
