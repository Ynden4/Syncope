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


class UnsupportedPlaylistMetadataError(InvalidM3U8Error):
    """The copy contains comments or directives this slice cannot preserve."""


class PlaylistRenderLimitError(InvalidM3U8Error):
    """The generated playlist would exceed the fixed file-size limit."""


class PlaylistPublishRejected(DomainError):  # noqa: N818 - contract name
    """Publication is proven not to have been dispatched or to have replaced nothing."""


class PlaylistPublishUncertain(DomainError):  # noqa: N818 - contract name
    """Publication may have happened; the outcome cannot be proven."""


class InvalidPlaylistPublishRequestError(DomainError):
    """A replacement request violates the guarded publication contract."""


__all__ = [
    "InvalidM3U8Error",
    "InvalidPlaylistEncodingError",
    "InvalidPlaylistFilterError",
    "InvalidPlaylistIdError",
    "InvalidPlaylistPathError",
    "InvalidPlaylistPublishRequestError",
    "PlaylistError",
    "PlaylistPathError",
    "PlaylistPublishRejected",
    "PlaylistPublishUncertain",
    "PlaylistRenderLimitError",
    "TooManyPlaylistEntriesError",
    "UnsupportedHlsPlaylistError",
    "UnsupportedPlaylistMetadataError",
    "UnsupportedPlaylistReferenceError",
]
