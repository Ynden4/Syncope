"""Errors of the matching application slice."""

from syncope.application.errors import ApplicationError


class MatchingLimitExceededError(ApplicationError):
    """Raised when a bounded matching execution limit is exceeded."""


__all__ = ["MatchingLimitExceededError"]
