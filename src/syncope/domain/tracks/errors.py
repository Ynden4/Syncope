"""Track domain errors."""

from syncope.exceptions import DomainError


class InvalidTrackDurationError(DomainError):
    """Raised when a track duration is not a positive number of seconds."""


class TrackNotFoundError(DomainError):
    """Raised when a track to be removed is not present in its collection."""
