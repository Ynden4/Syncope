"""Playlist domain errors."""

from syncope.exceptions import DomainError


class InvalidPlaylistFilterError(DomainError):
    """Raised when a playlist filter has inconsistent parameters."""
