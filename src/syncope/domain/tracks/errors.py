"""Track domain errors."""

from syncope.exceptions import DomainError


class InvalidTrackIdError(DomainError):
    """Raised when a persistent track identifier is empty."""


class InvalidTrackDurationError(DomainError):
    """Raised when a track duration is not a positive number of seconds."""


class TrackNotInListError(DomainError):
    """Raised when removing a track that is not in the list."""


class InvalidTrackFilterError(DomainError):
    """Raised when a track filter has inconsistent parameters."""


class InvalidTrackObservationError(DomainError):
    """Raised when a location observation is inconsistent with the track."""
