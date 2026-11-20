"""Playlist domain errors."""

from syncope.exceptions import DomainError


class InvalidPlaylistFilterError(DomainError):
    """Raised when a playlist filter has inconsistent parameters."""


class InvalidPlaylistIdError(DomainError):
    """Raised when a persistent playlist identifier is empty."""


class PlaylistError(DomainError):
    """Root error of playlist file parsing and path resolution."""


class InvalidM3U8Error(PlaylistError):
    """The whole M3U8 file cannot be imported."""


class InvalidPlaylistEncodingError(InvalidM3U8Error):
    """The file is not strict UTF-8 (a leading BOM is the only tolerated prefix)."""


class UnsupportedHlsPlaylistError(InvalidM3U8Error):
    """The file contains an `#EXT-X-*` directive and is an HLS manifest, not a track list."""


class TooManyPlaylistEntriesError(InvalidM3U8Error):
    """The file exceeds the fixed entry limit and must not be truncated."""


class PlaylistPathError(PlaylistError):
    """One entry line cannot be turned into a managed device location."""


class InvalidPlaylistPathError(PlaylistPathError):
    """The entry is syntactically invalid, escapes its root or is excluded."""


class UnsupportedPlaylistReferenceError(PlaylistPathError):
    """The entry is a URI, UNC or network reference; references are not imported."""
