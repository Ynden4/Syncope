"""Persistence layer: SQLAlchemy models, mappers, repositories and migrations (ADR-0018)."""

from syncope.db.database import DEFAULT_DATABASE_URL, Database
from syncope.db.repositories import (
    DeviceLocationResolver,
    LocationResolverProtocol,
    SqlPlaylistRepository,
    SqlTaskJournalRepository,
    SqlTrackRepository,
)
from syncope.db.schema import SchemaMismatchError, verify_schema
from syncope.db.unit_of_work import SqlUnitOfWork

__all__ = [
    "DEFAULT_DATABASE_URL",
    "Database",
    "DeviceLocationResolver",
    "LocationResolverProtocol",
    "SchemaMismatchError",
    "SqlPlaylistRepository",
    "SqlTaskJournalRepository",
    "SqlTrackRepository",
    "SqlUnitOfWork",
    "verify_schema",
]
