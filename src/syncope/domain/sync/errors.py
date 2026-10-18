"""Sync domain errors."""

from syncope.exceptions import DomainError


class InvalidSyncActionError(DomainError):
    """Raised when a sync action combines incompatible fields."""
