"""Playlist domain errors."""

from syncope.exceptions import DomainError


class InvalidPlaylistFilterError(DomainError):
    """Raised when a playlist filter has inconsistent parameters."""


class InvalidPlaylistIdError(DomainError):
    """Raised when a persistent playlist identifier is empty."""
