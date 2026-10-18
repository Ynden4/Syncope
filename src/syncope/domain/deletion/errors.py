"""Deletion domain errors."""

from syncope.exceptions import DomainError


class InvalidDeletionStepError(DomainError):
    """Raised when a deletion step record has an inconsistent target."""


class UnscannedTrackError(DomainError):
    """Raised when a deletion plan is built for a track whose locations are unknown."""
