"""Translation of SQLAlchemy failures into persistence-layer errors."""

from __future__ import annotations

from typing import NoReturn

from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from syncope.db.errors import (
    DatabaseOperationError,
    DataIntegrityError,
    DuplicateLocationError,
    DuplicatePlaylistError,
    DuplicateTrackError,
    MissingTrackReferenceError,
    PlaylistLocationConflictError,
)


def _message(exc: IntegrityError) -> str:
    return str(exc.orig) if exc.orig is not None else str(exc)


def _integrity_error(exc: IntegrityError) -> DataIntegrityError:
    message = _message(exc)
    normalized = message.casefold()
    if "unique constraint failed: tracks.track_id" in normalized:
        return DuplicateTrackError(message)
    if "unique constraint failed: playlists.playlist_id" in normalized:
        return DuplicatePlaylistError(message)
    if "unique constraint failed: playlists.device_id" in normalized and "playlists.location_key" in normalized:
        return PlaylistLocationConflictError(message)
    if "unique constraint failed: track_locations" in normalized:
        return DuplicateLocationError(message)
    if "foreign key constraint failed" in normalized:
        return MissingTrackReferenceError(message)
    return DataIntegrityError(message)


def raise_mapped(exc: SQLAlchemyError, *, operation: str) -> NoReturn:
    """Raise a concrete persistence error; cancellation is never passed here."""
    if isinstance(exc, IntegrityError):
        raise _integrity_error(exc) from exc
    raise DatabaseOperationError(f"{operation} failed: {exc}") from exc
