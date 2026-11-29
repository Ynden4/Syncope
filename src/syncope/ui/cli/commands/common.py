"""Shared helpers for CLI command handlers."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any, cast

from syncope.application.errors import InvalidRequestError
from syncope.bootstrap.runtime import CliRuntime
from syncope.bootstrap.runtime import open_runtime as _default_open_runtime

PRESENTER_INTERVAL = 0.5

_PLAN_ID_CHARS = frozenset("0123456789abcdef")


def open_runtime(*args: Any, **kwargs: Any) -> AbstractAsyncContextManager[CliRuntime]:
    """Resolve the runtime opener through `syncope.main` so test injection keeps working."""
    import syncope.main as application_cli

    opener = cast(
        Callable[..., AbstractAsyncContextManager[CliRuntime]],
        getattr(application_cli, "open_runtime", _default_open_runtime),
    )
    return opener(*args, **kwargs)


def _require_plan_id(value: str) -> str:
    if len(value) != 32 or any(char not in _PLAN_ID_CHARS for char in value):
        raise InvalidRequestError("plan id must be 32 lowercase hex characters")
    return value


def _plan_id_argument(args: argparse.Namespace) -> str:
    positional = getattr(args, "plan_id", None)
    option = getattr(args, "plan_id_option", None)
    if positional is not None and option is not None:
        raise InvalidRequestError("plan id must be supplied once")
    value = positional if positional is not None else option
    if value is None:
        raise InvalidRequestError("plan id is required")
    return _require_plan_id(value)


__all__ = [
    "PRESENTER_INTERVAL",
    "_plan_id_argument",
    "_require_plan_id",
    "open_runtime",
]
