"""Errors of the playlist ingestion service.

Per-file failures derive from `PlaylistFileError` and become bounded
diagnostics while the scan continues. Transport-session loss and configuration
errors are never swallowed per file.
"""

from syncope.application.errors import ApplicationError, InvalidRequestError


class PlaylistScanError(ApplicationError):
    """Root error of playlist ingestion."""


class PlaylistFileError(PlaylistScanError):
    """Expected failure of one playlist file; the scan records it and continues."""


class PlaylistTooLargeError(PlaylistFileError):
    """The file exceeds the fixed playlist size limit."""


class PlaylistSourceChangedError(PlaylistFileError):
    """The observed file no longer matches the size/mtime seen during enumeration."""


class PlaylistUnsafePathError(PlaylistFileError):
    """A path failed the transport's resolved-containment or link checks."""


class PlaylistReadError(PlaylistFileError):
    """A local read or temporary-file preparation failed for one file."""


class PlaylistTransportError(PlaylistScanError):
    """The transport session itself is lost; the whole task must fail."""


class UnknownPlaylistError(InvalidRequestError):
    """Raised when a playlist id is not present."""
