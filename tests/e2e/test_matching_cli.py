"""CLI matching E2E: scoped catalog snapshot, JSON report and unchanged catalog."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from factories.task_runtime import cli, migrate


def write_config(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    config = {
        "schema_version": 1,
        "database": {"url": "sqlite+aiosqlite:///journal.sqlite3"},
        "logging": {"file": None, "console": False},
        "files": {"directory_pairs": "directory_pairs.yaml", "playlist_pairs": "absent-playlists.yaml"},
        "devices": {
            "master": "pc",
            "items": [
                {"id": "pc", "kind": "windows", "name": "PC", "enabled": True},
                {"id": "laptop", "kind": "windows", "name": "Laptop", "enabled": True},
            ],
        },
    }
    path = directory / "config.yaml"
    path.write_text(json.dumps(config), encoding="utf-8")
    pairs = {
        "schema_version": 1,
        "targets": {"pc": r"C:\Music", "laptop": r"D:\Music"},
        "pairs": [
            {
                "id": "pair",
                "slot": "music",
                "paths": {"pc": r"C:\Music", "laptop": r"D:\Music"},
            }
        ],
    }
    (directory / "directory_pairs.yaml").write_text(json.dumps(pairs), encoding="utf-8")
    return path


def insert_track(
    connection: sqlite3.Connection,
    *,
    track_id: str,
    device_id: str,
    raw_path: str,
    path_key: str,
    filename: str = "Song.mp3",
) -> None:
    connection.execute(
        "INSERT INTO tracks (track_id, filename, filename_fold, duration, meta_hash, artist, title, "
        "artist_fold, title_fold, locations_scanned) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
        (track_id, filename, filename.casefold(), 180, f"hash-{track_id}", "Artist", "Title", "artist", "title"),
    )
    connection.execute(
        "INSERT INTO track_locations (track_id, device_id, path_key, raw_path, platform, path_key_raw, "
        "path_key_folded) VALUES (?, ?, ?, ?, 'windows', ?, ?)",
        (track_id, device_id, path_key, raw_path, path_key, path_key),
    )


def test_matching_run_reports_candidates_and_leaves_catalog_unchanged(tmp_path: Path) -> None:
    config = write_config(tmp_path / "runtime")
    database = config.parent / "journal.sqlite3"
    migrate(database)
    with sqlite3.connect(database) as connection:
        insert_track(
            connection,
            track_id="pc-song",
            device_id="pc",
            raw_path=r"C:\Music\Song.mp3",
            path_key="c:/music/song.mp3",
        )
        insert_track(
            connection,
            track_id="pc-outside",
            device_id="pc",
            raw_path=r"C:\Other\Song.mp3",
            path_key="c:/other/song.mp3",
        )
        insert_track(
            connection,
            track_id="laptop-song",
            device_id="laptop",
            raw_path=r"D:\Music\Song.mp3",
            path_key="d:/music/song.mp3",
        )
        before = {
            "tracks": connection.execute("SELECT COUNT(*) FROM tracks").fetchone(),
            "locations": connection.execute("SELECT COUNT(*) FROM track_locations").fetchone(),
        }

    result = cli(
        config,
        "matching",
        "run",
        "--local-device",
        "pc",
        "--remote-device",
        "laptop",
        "--json",
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["task"]["kind"] == "matching"
    assert payload["task"]["state"] == "succeeded"
    assert payload["task"]["summary"]["candidate_pairs"] == 2
    report = payload["report"]
    assert report["version"] == 1
    assert [(item["local_track_id"], item["remote_track_id"]) for item in report["candidates"]] == [
        ("pc-outside", "laptop-song"),
        ("pc-song", "laptop-song"),
    ]
    assert all(item["accepted"] for item in report["candidates"])
    assert report["unmatched_local"] == [] and report["unmatched_remote"] == []
    assert "path_key" not in result.stdout and "digest" not in result.stdout
    assert r"C:\Music" not in result.stdout and r"D:\Music" not in result.stdout

    with sqlite3.connect(database) as connection:
        after = {
            "tracks": connection.execute("SELECT COUNT(*) FROM tracks").fetchone(),
            "locations": connection.execute("SELECT COUNT(*) FROM track_locations").fetchone(),
        }
        assert connection.execute("SELECT COUNT(*) FROM task_journal WHERE kind = 'matching'").fetchone() == (1,)
    assert after == before

    task_id = payload["task"]["task_id"]
    shown = cli(config, "tasks", "show", task_id, "--json")
    assert shown.returncode == 0, shown.stderr
    assert json.loads(shown.stdout) == payload["task"]
    listed = cli(config, "tasks", "list", "--state", "succeeded", "--limit", "1", "--json")
    assert listed.returncode == 0, listed.stderr
    assert [item["task_id"] for item in json.loads(listed.stdout)["items"]] == [task_id]


def test_matching_pair_scope_excludes_locations_outside_the_pair(tmp_path: Path) -> None:
    config = write_config(tmp_path / "runtime")
    database = config.parent / "journal.sqlite3"
    migrate(database)
    with sqlite3.connect(database) as connection:
        insert_track(
            connection,
            track_id="pc-song",
            device_id="pc",
            raw_path=r"C:\Music\Song.mp3",
            path_key="c:/music/song.mp3",
        )
        insert_track(
            connection,
            track_id="pc-outside",
            device_id="pc",
            raw_path=r"C:\Other\Song.mp3",
            path_key="c:/other/song.mp3",
        )
        insert_track(
            connection,
            track_id="laptop-song",
            device_id="laptop",
            raw_path=r"D:\Music\Song.mp3",
            path_key="d:/music/song.mp3",
        )

    result = cli(
        config,
        "matching",
        "run",
        "--local-device",
        "pc",
        "--remote-device",
        "laptop",
        "--pair",
        "pair",
        "--json",
    )

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)["report"]
    assert [(item["local_track_id"], item["remote_track_id"]) for item in report["candidates"]] == [
        ("pc-song", "laptop-song")
    ]


def test_matching_invalid_requests_create_no_tasks(tmp_path: Path) -> None:
    config = write_config(tmp_path / "runtime")
    database = config.parent / "journal.sqlite3"
    migrate(database)

    same = cli(config, "matching", "run", "--local-device", "pc", "--remote-device", "pc", "--json")
    assert same.returncode == 2, same.stderr
    assert json.loads(same.stdout)["error"]["type"] == "InvalidRequestError"
    unknown_pair = cli(
        config,
        "matching",
        "run",
        "--local-device",
        "pc",
        "--remote-device",
        "laptop",
        "--pair",
        "missing",
        "--json",
    )
    assert unknown_pair.returncode == 2, unknown_pair.stderr
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM task_journal").fetchone() == (0,)
