"""Errors raised by the logging runtime."""

from syncope.exceptions import SyncopeBaseError


class LoggingError(SyncopeBaseError):
    """Base error of the `syncope.logging` package."""


class LoggingStartupError(LoggingError):
    """The logging runtime could not be started; no resources are left behind."""


class LoggingStateError(LoggingError):
    """A lifecycle operation is not allowed in the current runtime state."""


__all__ = ["LoggingError", "LoggingStartupError", "LoggingStateError"]
