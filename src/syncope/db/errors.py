"""Errors of the persistence layer (ADR-0018, ADR-0020)."""

from syncope.exceptions import DatabaseError


class SchemaMismatchError(DatabaseError):
    """Raised when the database schema does not match the expected Alembic head."""


class DatabaseConfigurationError(DatabaseError):
    """Raised when the database configuration is invalid."""


class DatabaseOperationError(DatabaseError):
    """Raised when a storage operation fails for an unexpected reason."""


class DatabaseTransactionError(DatabaseError):
    """Raised when a transaction cannot be committed or rolled back."""


class DatabaseMappingError(DatabaseError):
    """Raised when a persisted row cannot be represented as a domain object."""


class DataIntegrityError(DatabaseError):
    """Raised when a storage constraint rejects a write."""


class DuplicateTrackError(DataIntegrityError):
    """Raised when a track identity already exists."""


class TrackNotFoundError(DataIntegrityError):
    """Raised when a track to update does not exist."""


class DuplicateLocationError(DataIntegrityError):
    """Raised when one track contains two platform-equivalent locations."""


class DuplicatePlaylistError(DataIntegrityError):
    """Raised when a playlist identity already exists."""


class PlaylistNotFoundError(DataIntegrityError):
    """Raised when a playlist to update does not exist."""


class PlaylistLocationConflictError(DataIntegrityError):
    """Raised when a playlist location is already owned by another playlist."""


class MissingTrackReferenceError(DataIntegrityError):
    """Raised when a playlist references a track that is not catalogued."""


class FullSyncRunError(DataIntegrityError):
    """Raised when a full-sync run ledger write is invalid or stale."""


class UnsupportedTrackFilterError(DatabaseError):
    """Raised when a track filter cannot be translated by this adapter."""


class RegexExecutionTimeoutError(DatabaseError):
    """Raised when regex evaluation exceeds its deadline."""


class RegexWorkerError(DatabaseError):
    """Raised when the isolated regex worker fails."""


class UnitOfWorkStateError(DatabaseError):
    """Raised when a UnitOfWork operation is used outside its active context."""


__all__ = [
    "DataIntegrityError",
    "DatabaseConfigurationError",
    "DatabaseError",
    "DatabaseMappingError",
    "DatabaseOperationError",
    "DatabaseTransactionError",
    "DuplicateLocationError",
    "DuplicatePlaylistError",
    "DuplicateTrackError",
    "FullSyncRunError",
    "MissingTrackReferenceError",
    "PlaylistLocationConflictError",
    "PlaylistNotFoundError",
    "RegexExecutionTimeoutError",
    "RegexWorkerError",
    "SchemaMismatchError",
    "TrackNotFoundError",
    "UnitOfWorkStateError",
    "UnsupportedTrackFilterError",
]
