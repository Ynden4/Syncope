"""Integration tests for Alembic migrations against a temporary SQLite database."""

import sqlite3
from pathlib import Path

from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[3]
CATALOG_TABLES = {"tracks", "track_locations", "playlists", "playlist_entries"}


def _config(database: Path) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "src" / "syncope" / "db" / "migrations"))
    config.set_main_option("prepend_sys_path", str(ROOT / "src"))
    config.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{database.as_posix()}")
    return config


def _tables(database: Path) -> set[str]:
    with sqlite3.connect(database) as connection:
        return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _indexes(database: Path) -> set[str]:
    with sqlite3.connect(database) as connection:
        return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}


def test_migrations_round_trip_and_no_diff(tmp_path: Path) -> None:
    database = tmp_path / "catalog" / "syncope.sqlite3"
    config = _config(database)

    command.upgrade(config, "head")
    assert _tables(database) >= CATALOG_TABLES
    indexes = _indexes(database)
    assert "ix_tracks_track_id" in indexes
    assert "ix_tracks_meta_hash" in indexes
    assert "ix_track_locations_device_path" in indexes
    assert "ix_playlists_name_fold" in indexes
    assert "ix_playlist_entries_track_id" in indexes

    command.check(config)

    command.downgrade(config, "base")
    assert not (CATALOG_TABLES & _tables(database))

    command.upgrade(config, "head")
    assert _tables(database) >= CATALOG_TABLES
    command.check(config)


def test_alembic_database_url_x_argument(tmp_path: Path) -> None:
    database = tmp_path / "explicit.sqlite3"
    config = _config(tmp_path / "ignored.sqlite3")
    config.cmd_opts = type("Options", (), {"x": [f"db_url=sqlite+aiosqlite:///{database.as_posix()}"]})()

    command.upgrade(config, "head")

    assert _tables(database) >= CATALOG_TABLES


def test_alembic_database_url_environment(tmp_path: Path, monkeypatch) -> None:
    database = tmp_path / "from-env.sqlite3"
    monkeypatch.setenv("SYNCOPE_DATABASE_URL", f"sqlite+aiosqlite:///{database.as_posix()}")
    config = _config(tmp_path / "ignored.sqlite3")

    command.upgrade(config, "head")

    assert _tables(database) >= CATALOG_TABLES
