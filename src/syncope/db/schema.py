"""Schema compatibility check against the Alembic head (ADR-0026).

The application never creates or migrates the schema itself: migrations run
explicitly through the existing Alembic workflow. An incompatible schema is a
clear refusal with an upgrade instruction.
"""

from __future__ import annotations

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text

from syncope.db.database import Database
from syncope.db.errors import DatabaseError


class SchemaMismatchError(DatabaseError):
    """Raised when the database schema does not match the expected Alembic head."""


def expected_head() -> str:
    """Revision id of the current migration head shipped with the package."""
    scripts = Path(__file__).resolve().parent / "migrations"
    config = Config()
    config.set_main_option("script_location", str(scripts))
    heads = ScriptDirectory.from_config(config).get_heads()
    if len(heads) != 1:
        raise SchemaMismatchError(f"expected exactly one migration head, found: {sorted(heads)}")
    return heads[0]


async def verify_schema(database: Database) -> None:
    """Refuse to run against a missing, outdated or unknown schema version."""
    async with database.engine.connect() as connection:
        rows = await connection.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))
        tables = {row[0] for row in rows}
        required = {
            "alembic_version",
            "task_journal",
            "task_journal_events",
            "tracks",
            "playlists",
            "sync_plans",
            "sync_steps",
            "deletion_plans",
            "deletion_steps",
            "playlist_sync_plans",
            "playlist_sync_steps",
            "playlist_sync_audio_guards",
            "playlist_sync_duplicates",
            "playlist_sync_issues",
            "playlist_scan_reports",
            "full_sync_runs",
            "full_sync_actions",
        }
        if not required <= tables:
            raise SchemaMismatchError(
                "the database is missing required schema tables; run `alembic upgrade head` before starting Syncope"
            )
        result = await connection.execute(text("SELECT version_num FROM alembic_version"))
        versions = [row[0] for row in result]
    head = expected_head()
    if versions != [head]:
        raise SchemaMismatchError(
            f"database schema version {versions!r} does not match the required {head!r}; "
            "run `alembic upgrade head` and retry"
        )
