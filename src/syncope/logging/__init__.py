"""Explicit, isolated logging for the `syncope` logger namespace.

Importing this package neither configures logging nor starts threads. Use
`logging_options()` from `syncope.config` to convert the configuration, then
start and close the runtime explicitly::

    from syncope.config import logging_options
    from syncope.logging import start_logging

    options = logging_options(config, base_dir)
    async with await start_logging(options, redacted_values=(token,)) as runtime:
        ...

Only the `syncope` logger and its descendants are managed; the root logger,
third-party loggers and Alembic are left untouched.
"""

from syncope.logging._runtime import (
    LOGGER_NAME,
    QUEUE_CAPACITY,
    WORKER_THREAD_NAME,
    LoggingRuntime,
    LoggingStats,
    start_logging,
)
from syncope.logging.errors import LoggingError, LoggingStartupError, LoggingStateError

__all__ = [
    "LOGGER_NAME",
    "QUEUE_CAPACITY",
    "WORKER_THREAD_NAME",
    "LoggingError",
    "LoggingRuntime",
    "LoggingStartupError",
    "LoggingStateError",
    "LoggingStats",
    "start_logging",
]
