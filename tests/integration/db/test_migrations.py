"""Integration tests for Alembic migrations against a temporary SQLite database."""

import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[3]
CATALOG_TABLES = {"tracks", "track_locations", "playlists", "playlist_entries"}
TASK_TABLES = {"task_journal", "task_journal_events"}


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


def test_catalog_upgrade_refuses_duplicate_physical_locations(tmp_path: Path) -> None:
    from factories.task_runtime import migrate

    database = tmp_path / "duplicates.sqlite3"
    config = migrate(database, "0002")
    with sqlite3.connect(database) as connection:
        for track_id in ("first", "second"):
            connection.execute(
                "INSERT INTO tracks (track_id, filename, filename_fold, duration, meta_hash) VALUES (?, ?, ?, ?, ?)",
                (track_id, "song.mp3", "song.mp3", 120, f"hash-{track_id}"),
            )
            connection.execute(
                "INSERT INTO track_locations (track_id, device_id, path_key, raw_path, platform, "
                "path_key_raw, path_key_folded) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    track_id,
                    "pc",
                    "c:/music/song.mp3",
                    r"C:\Music\song.mp3",
                    "windows",
                    "c:/music/song.mp3",
                    "c:/music/song.mp3",
                ),
            )
    with pytest.raises(RuntimeError, match="resolve them explicitly"):
        command.upgrade(config, "head")


def test_catalog_upgrade_adds_facts_and_downgrade_deletes_catalog_tasks(tmp_path: Path) -> None:
    from factories.task_runtime import migrate

    database = tmp_path / "catalog.sqlite3"
    config = migrate(database)
    with sqlite3.connect(database) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(track_locations)")}
        assert {"size", "modified_at", "last_observed_at", "source_task_id", "fast_hash_digest"} <= columns
        connection.execute(
            "INSERT INTO task_journal (task_id, kind, device_id, state, version, payload_version, "
            "created_at, updated_at, context) VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?)",
            ("catalog-task", "catalog_scan", "pc", "succeeded", 3, 2, "{}"),
        )
        connection.execute(
            "INSERT INTO task_journal (task_id, kind, device_id, state, version, payload_version, "
            "created_at, updated_at, context) VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?)",
            ("scan-task", "device_scan", "pc", "succeeded", 3, 1, "{}"),
        )
        connection.execute(
            "INSERT INTO task_journal_events (task_id, sequence, timestamp, event_type, payload) "
            "VALUES (?, ?, CURRENT_TIMESTAMP, ?, ?)",
            ("catalog-task", 1, "created", "{}"),
        )
        connection.execute(
            "INSERT INTO task_journal_events (task_id, sequence, timestamp, event_type, payload) "
            "VALUES (?, ?, CURRENT_TIMESTAMP, ?, ?)",
            ("scan-task", 1, "created", "{}"),
        )
    command.downgrade(config, "0002")
    with sqlite3.connect(database) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(track_locations)")}
        assert "size" not in columns and "source_task_id" not in columns
        assert connection.execute("SELECT task_id FROM task_journal ORDER BY task_id").fetchall() == [("scan-task",)]
        assert connection.execute("SELECT task_id FROM task_journal_events").fetchall() == [("scan-task",)]
    command.upgrade(config, "head")
    command.check(config)


def test_catalog_sync_rename_maps_kinds_and_preserves_ledgers(tmp_path: Path) -> None:
    from factories.task_runtime import migrate

    database = tmp_path / "catalog-sync-rename.sqlite3"
    config = migrate(database, "0010")
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        for task_id, kind in (
            ("plan-task", "sync_plan"),
            ("apply-task", "sync_apply"),
            ("playlist-plan-task", "playlist_sync_plan"),
            ("playlist-apply-task", "playlist_sync_apply"),
        ):
            connection.execute(
                "INSERT INTO task_journal (task_id, kind, device_id, state, version, payload_version, "
                "created_at, updated_at, context) VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?)",
                (task_id, kind, "pc", "succeeded", 3, 1, "{}"),
            )
            connection.execute(
                "INSERT INTO task_journal_events (task_id, sequence, timestamp, event_type, payload) "
                "VALUES (?, ?, CURRENT_TIMESTAMP, ?, ?)",
                (task_id, 1, "created", "{}"),
            )
        connection.execute(
            "INSERT INTO sync_plans (plan_id, plan_task_id, artifact, artifact_sha256) VALUES (?, ?, ?, ?)",
            ("p" * 32, "plan-task", "{}", "a" * 64),
        )
        connection.execute(
            "INSERT INTO sync_steps (plan_id, action_index, state) VALUES (?, 0, 'pending')", ("p" * 32,)
        )
        connection.execute(
            "INSERT INTO playlist_sync_plans (plan_id, plan_task_id, artifact, artifact_sha256, apply_task_id) "
            "VALUES (?, ?, ?, ?, ?)",
            ("q" * 32, "playlist-plan-task", "{}", "b" * 64, "playlist-apply-task"),
        )
        connection.execute(
            "INSERT INTO playlist_sync_steps (plan_id, action_index, state) VALUES (?, 0, 'pending')",
            ("q" * 32,),
        )
        connection.execute(
            "INSERT INTO playlist_sync_audio_guards (plan_id, action_index, device_id, path, physical_key, "
            "size, modified_at, sha256, track_id) VALUES (?, 0, 'pc', ?, ?, 1, CURRENT_TIMESTAMP, NULL, 'track')",
            ("q" * 32, r"C:\Music\a.mp3", "a.mp3"),
        )
        connection.execute(
            "INSERT INTO playlist_sync_duplicates (plan_id, device_id, kept_position, duplicate_position, "
            "evidence, removed) VALUES (?, 'pc', 0, 1, 'same_path', 1)",
            ("q" * 32,),
        )
        connection.execute(
            "INSERT INTO playlist_sync_issues (plan_id, code, device_id, line, blocking) "
            "VALUES (?, 'unmatched', 'pc', 2, 0)",
            ("q" * 32,),
        )
        connection.execute(
            "INSERT INTO playlist_scan_reports (task_id, proposal_json, score_bps, matched_by, status) "
            "VALUES ('playlist-plan-task', '{}', 9000, 'name', 'eligible')"
        )

    command.upgrade(config, "head")
    command.check(config)
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        assert connection.execute("SELECT task_id, kind FROM task_journal ORDER BY task_id").fetchall() == [
            ("apply-task", "catalog_sync_apply"),
            ("plan-task", "catalog_sync_plan"),
            ("playlist-apply-task", "playlist_sync_apply"),
            ("playlist-plan-task", "playlist_sync_plan"),
        ]
        assert connection.execute("SELECT plan_id, artifact FROM sync_plans").fetchall() == [("p" * 32, "{}")]
        assert connection.execute("SELECT plan_id, action_index FROM sync_steps").fetchall() == [("p" * 32, 0)]
        assert connection.execute("SELECT plan_id FROM playlist_sync_plans").fetchall() == [("q" * 32,)]
        assert connection.execute("SELECT plan_id, action_index FROM playlist_sync_steps").fetchall() == [("q" * 32, 0)]
        assert connection.execute("SELECT track_id FROM playlist_sync_audio_guards").fetchall() == [("track",)]
        assert connection.execute("SELECT plan_id FROM playlist_sync_duplicates").fetchall() == [("q" * 32,)]
        assert connection.execute("SELECT code FROM playlist_sync_issues").fetchall() == [("unmatched",)]
        assert connection.execute("SELECT task_id FROM playlist_scan_reports").fetchall() == [("playlist-plan-task",)]
        assert connection.execute("SELECT COUNT(*) FROM task_journal_events").fetchone() == (4,)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO task_journal (task_id, kind, device_id, state, version, payload_version, "
                "created_at, updated_at, context) VALUES ('legacy-task', 'sync_plan', 'pc', 'succeeded', 3, 1, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, '{}')"
            )

    command.downgrade(config, "0010")
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        assert connection.execute("SELECT task_id, kind FROM task_journal ORDER BY task_id").fetchall() == [
            ("apply-task", "sync_apply"),
            ("plan-task", "sync_plan"),
            ("playlist-apply-task", "playlist_sync_apply"),
            ("playlist-plan-task", "playlist_sync_plan"),
        ]
        assert connection.execute("SELECT plan_id FROM sync_plans").fetchall() == [("p" * 32,)]
        assert connection.execute("SELECT plan_id FROM playlist_sync_plans").fetchall() == [("q" * 32,)]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []

    command.upgrade(config, "head")
    command.check(config)


def test_playlist_delete_action_kind_upgrade_and_downgrade(tmp_path: Path) -> None:
    from factories.task_runtime import migrate

    database = tmp_path / "playlist-delete-actions.sqlite3"
    config = migrate(database, "0012")
    statement = (
        "INSERT INTO full_sync_actions "
        "(task_id, action_index, phase, kind, subplan_index, state, updated_at) "
        "VALUES ('task', 0, 'omni_delete', 'playlist_delete', 0, 'pending', CURRENT_TIMESTAMP)"
    )
    with sqlite3.connect(database) as connection, pytest.raises(sqlite3.IntegrityError):
        connection.execute(statement)
    command.upgrade(config, "head")
    command.check(config)
    with sqlite3.connect(database) as connection:
        connection.execute(statement)
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(statement.replace("'playlist_delete'", "'unknown_kind'"))
    command.downgrade(config, "0012")
    with sqlite3.connect(database) as connection, pytest.raises(sqlite3.IntegrityError):
        connection.execute(statement)
    command.upgrade(config, "head")
    command.check(config)


def test_raw_tags_column_upgrade_downgrade_and_legacy_null(tmp_path: Path) -> None:
    from factories.task_runtime import migrate

    database = tmp_path / "raw-tags.sqlite3"
    config = migrate(database, "0003")
    with sqlite3.connect(database) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(tracks)")}
        assert "raw_tags" not in columns
        connection.execute(
            "INSERT INTO tracks (track_id, filename, filename_fold, duration, meta_hash) VALUES (?, ?, ?, ?, ?)",
            ("legacy-track", "song.mp3", "song.mp3", 120, "legacy-hash"),
        )

    command.upgrade(config, "head")
    command.check(config)
    with sqlite3.connect(database) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(tracks)")}
        assert "raw_tags" in columns
        assert connection.execute("SELECT raw_tags FROM tracks").fetchall() == [(None,)]

    command.downgrade(config, "0003")
    with sqlite3.connect(database) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(tracks)")}
        assert "raw_tags" not in columns
        assert connection.execute("SELECT track_id FROM tracks").fetchall() == [("legacy-track",)]

    command.upgrade(config, "head")
    command.check(config)


def test_task_slice_upgrade_downgrade_preserves_catalog(tmp_path: Path) -> None:
    from factories.task_runtime import migrate

    database = tmp_path / "upgrade.sqlite3"
    config = migrate(database, "0001")
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO tracks (track_id, filename, filename_fold, duration, meta_hash) VALUES (?, ?, ?, ?, ?)",
            ("original-track", "song.mp3", "song.mp3", 120, "original-hash"),
        )
        connection.execute(
            "INSERT INTO playlists (playlist_id, name, name_fold, filename, relative_path, "
            "device_id, raw_path, location_key, format) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "original-playlist",
                "Original",
                "original",
                "original.m3u8",
                "original.m3u8",
                "pc",
                r"C:\Music\original.m3u8",
                "original-key",
                "m3u8",
            ),
        )
        connection.execute(
            "INSERT INTO playlist_entries (playlist_id, position, track_id) VALUES (1, 0, ?)", ("original-track",)
        )
    command.upgrade(config, "head")
    assert _tables(database) >= CATALOG_TABLES | TASK_TABLES
    command.check(config)
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT track_id, meta_hash FROM tracks").fetchall() == [
            ("original-track", "original-hash")
        ]
        assert connection.execute("SELECT playlist_id, name FROM playlists").fetchall() == [
            ("original-playlist", "Original")
        ]
        assert connection.execute("SELECT track_id FROM playlist_entries").fetchall() == [("original-track",)]
    command.downgrade(config, "0001")
    assert not (_tables(database) & TASK_TABLES)
    assert _tables(database) >= CATALOG_TABLES
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT track_id FROM tracks").fetchall() == [("original-track",)]
        assert connection.execute("SELECT playlist_id FROM playlists").fetchall() == [("original-playlist",)]
        assert connection.execute("SELECT track_id FROM playlist_entries").fetchall() == [("original-track",)]


def test_playlist_scan_kind_upgrade_preserves_events_and_downgrade_removes_only_new_history(
    tmp_path: Path,
) -> None:
    from factories.task_runtime import migrate

    database = tmp_path / "playlists.sqlite3"
    config = migrate(database, "0004")
    with sqlite3.connect(database) as connection:
        for task_id, kind, payload_version in (
            ("device-task", "device_scan", 1),
            ("catalog-task", "catalog_scan", 2),
        ):
            connection.execute(
                "INSERT INTO task_journal (task_id, kind, device_id, state, version, payload_version, "
                "created_at, updated_at, context) VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?)",
                (task_id, kind, "pc", "succeeded", 3, payload_version, "{}"),
            )
            connection.execute(
                "INSERT INTO task_journal_events (task_id, sequence, timestamp, event_type, payload) "
                "VALUES (?, ?, CURRENT_TIMESTAMP, ?, ?)",
                (task_id, 1, "created", "{}"),
            )

    command.upgrade(config, "head")
    command.check(config)
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT task_id FROM task_journal ORDER BY task_id").fetchall() == [
            ("catalog-task",),
            ("device-task",),
        ]
        assert connection.execute("SELECT task_id FROM task_journal_events ORDER BY task_id").fetchall() == [
            ("catalog-task",),
            ("device-task",),
        ]
        connection.execute(
            "INSERT INTO task_journal (task_id, kind, device_id, state, version, payload_version, "
            "created_at, updated_at, context) VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?)",
            ("playlist-task", "playlist_scan", "pc", "succeeded", 3, 1, "{}"),
        )
        connection.execute(
            "INSERT INTO task_journal_events (task_id, sequence, timestamp, event_type, payload) "
            "VALUES (?, ?, CURRENT_TIMESTAMP, ?, ?)",
            ("playlist-task", 1, "created", "{}"),
        )
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []

    command.downgrade(config, "0004")
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT task_id FROM task_journal ORDER BY task_id").fetchall() == [
            ("catalog-task",),
            ("device-task",),
        ]
        assert connection.execute("SELECT task_id FROM task_journal_events ORDER BY task_id").fetchall() == [
            ("catalog-task",),
            ("device-task",),
        ]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []

    command.upgrade(config, "head")
    command.check(config)


def test_matching_scan_kind_upgrade_preserves_events_and_downgrade_removes_only_new_history(
    tmp_path: Path,
) -> None:
    from factories.task_runtime import migrate

    database = tmp_path / "matching.sqlite3"
    config = migrate(database, "0005")
    with sqlite3.connect(database) as connection:
        for task_id, kind, payload_version in (
            ("device-task", "device_scan", 1),
            ("catalog-task", "catalog_scan", 2),
            ("playlist-task", "playlist_scan", 1),
        ):
            connection.execute(
                "INSERT INTO task_journal (task_id, kind, device_id, state, version, payload_version, "
                "created_at, updated_at, context) VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?)",
                (task_id, kind, "pc", "succeeded", 3, payload_version, "{}"),
            )
            connection.execute(
                "INSERT INTO task_journal_events (task_id, sequence, timestamp, event_type, payload) "
                "VALUES (?, ?, CURRENT_TIMESTAMP, ?, ?)",
                (task_id, 1, "created", "{}"),
            )

    command.upgrade(config, "head")
    command.check(config)
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT task_id FROM task_journal ORDER BY task_id").fetchall() == [
            ("catalog-task",),
            ("device-task",),
            ("playlist-task",),
        ]
        assert connection.execute("SELECT task_id FROM task_journal_events ORDER BY task_id").fetchall() == [
            ("catalog-task",),
            ("device-task",),
            ("playlist-task",),
        ]
        connection.execute(
            "INSERT INTO task_journal (task_id, kind, device_id, state, version, payload_version, "
            "created_at, updated_at, context) VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?)",
            ("matching-task", "matching", "pc", "succeeded", 3, 1, "{}"),
        )
        connection.execute(
            "INSERT INTO task_journal_events (task_id, sequence, timestamp, event_type, payload) "
            "VALUES (?, ?, CURRENT_TIMESTAMP, ?, ?)",
            ("matching-task", 1, "created", "{}"),
        )
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []

    command.downgrade(config, "0005")
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT task_id FROM task_journal ORDER BY task_id").fetchall() == [
            ("catalog-task",),
            ("device-task",),
            ("playlist-task",),
        ]
        assert connection.execute("SELECT task_id FROM task_journal_events ORDER BY task_id").fetchall() == [
            ("catalog-task",),
            ("device-task",),
            ("playlist-task",),
        ]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []

    command.upgrade(config, "head")
    command.check(config)


def test_sync_artifact_migration_seeds_0007_and_round_trips(tmp_path: Path) -> None:
    from factories.task_runtime import migrate

    database = tmp_path / "sync-artifacts.sqlite3"
    config = migrate(database, "0007")
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        for task_id, kind in (("plan-task", "sync_plan"), ("apply-task", "sync_apply")):
            connection.execute(
                "INSERT INTO task_journal (task_id, kind, device_id, state, version, payload_version, "
                "created_at, updated_at, context) VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?)",
                (task_id, kind, "pc", "succeeded", 3, 1, "{}"),
            )
            connection.execute(
                "INSERT INTO task_journal_events (task_id, sequence, timestamp, event_type, payload) "
                "VALUES (?, ?, CURRENT_TIMESTAMP, ?, ?)",
                (task_id, 1, "created", "{}"),
            )
        assert connection.execute("SELECT task_id FROM task_journal ORDER BY task_id").fetchall() == [
            ("apply-task",),
            ("plan-task",),
        ]

    command.upgrade(config, "head")
    command.check(config)
    assert {"sync_plans", "sync_steps"} <= _tables(database)
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        assert connection.execute("SELECT kind FROM task_journal ORDER BY task_id").fetchall() == [
            ("catalog_sync_apply",),
            ("catalog_sync_plan",),
        ]
        connection.execute(
            "INSERT INTO sync_plans (plan_id, plan_task_id, artifact, artifact_sha256) VALUES (?, ?, ?, ?)",
            ("p" * 32, "plan-task", "{}", "a" * 64),
        )
        connection.execute(
            "INSERT INTO sync_steps (plan_id, action_index, state, code, observation) VALUES (?, ?, ?, ?, ?)",
            ("p" * 32, 0, "pending", None, None),
        )
        connection.execute(
            "UPDATE sync_plans SET apply_task_id = ? WHERE plan_id = ?",
            ("apply-task", "p" * 32),
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO sync_steps (plan_id, action_index, state) VALUES (?, ?, ?)",
                ("p" * 32, -1, "pending"),
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO sync_steps (plan_id, action_index, state) VALUES (?, ?, ?)",
                ("p" * 32, 1, "unknown"),
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO sync_steps (plan_id, action_index, state, observation) VALUES (?, ?, ?, ?)",
                ("p" * 32, 2, "pending", "maybe"),
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO sync_plans (plan_id, plan_task_id, artifact, artifact_sha256) VALUES (?, ?, ?, ?)",
                ("q" * 32, "plan-task", "{}", "short"),
            )
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []

    command.downgrade(config, "0007")
    assert not ({"sync_plans", "sync_steps"} & _tables(database))
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT task_id FROM task_journal ORDER BY task_id").fetchall() == [
            ("apply-task",),
            ("plan-task",),
        ]
        assert connection.execute("SELECT task_id FROM task_journal_events ORDER BY task_id").fetchall() == [
            ("apply-task",),
            ("plan-task",),
        ]

    command.upgrade(config, "head")
    command.check(config)
