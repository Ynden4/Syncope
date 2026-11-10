"""Unit tests for the database engine wrapper."""

from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL

from syncope.db.database import DEFAULT_DATABASE_URL, Database, ensure_database_directory
from syncope.db.errors import DatabaseConfigurationError


def test_default_database_url() -> None:
    assert DEFAULT_DATABASE_URL == "sqlite+aiosqlite:///data/syncope.sqlite3"


def test_ensure_database_directory_creates_parent(tmp_path: Path) -> None:
    database = tmp_path / "nested" / "catalog" / "syncope.sqlite3"

    ensure_database_directory(URL.create("sqlite+aiosqlite", database=str(database)))

    assert database.parent.is_dir()


def test_ensure_database_directory_ignores_memory() -> None:
    ensure_database_directory("sqlite+aiosqlite:///:memory:")


async def test_pragmas_are_enabled(tmp_path: Path) -> None:
    database = Database(URL.create("sqlite+aiosqlite", database=str(tmp_path / "pragmas.sqlite3")))
    try:
        async with database.engine.connect() as connection:
            foreign_keys = (await connection.execute(text("PRAGMA foreign_keys"))).scalar_one()
            journal_mode = (await connection.execute(text("PRAGMA journal_mode"))).scalar_one()
            synchronous = (await connection.execute(text("PRAGMA synchronous"))).scalar_one()
        assert foreign_keys == 1
        assert journal_mode == "wal"
        assert synchronous == 1
    finally:
        await database.close()


async def test_close_is_idempotent(tmp_path: Path) -> None:
    database = Database(URL.create("sqlite+aiosqlite", database=str(tmp_path / "close.sqlite3")))

    await database.close()
    await database.close()


def test_non_positive_regex_timeout_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(DatabaseConfigurationError):
        Database(URL.create("sqlite+aiosqlite", database=str(tmp_path / "timeout.sqlite3")), regex_timeout=0)


def test_non_positive_busy_timeout_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(DatabaseConfigurationError):
        Database(URL.create("sqlite+aiosqlite", database=str(tmp_path / "busy.sqlite3")), busy_timeout=0)


async def test_engine_echo_option_is_applied(tmp_path: Path) -> None:
    database = Database(URL.create("sqlite+aiosqlite", database=str(tmp_path / "echo.sqlite3")), echo=True)
    try:
        assert database.engine.echo is True
    finally:
        await database.close()


async def test_default_engine_options(tmp_path: Path) -> None:
    database = Database(URL.create("sqlite+aiosqlite", database=str(tmp_path / "defaults.sqlite3")))
    try:
        assert database.engine.echo is False
    finally:
        await database.close()


def test_invalid_url_is_rejected() -> None:
    with pytest.raises(DatabaseConfigurationError):
        Database("not a database url")
