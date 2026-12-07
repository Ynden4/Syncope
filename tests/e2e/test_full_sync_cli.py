"""Subprocess acceptance for `sync run` and the full-sync ledger."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from factories.task_runtime import cli, migrate


def _write_two_local_devices(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    pc_root = directory / "pc"
    phone_root = directory / "phone"
    pc_root.mkdir(exist_ok=True)
    phone_root.mkdir(exist_ok=True)
    kind = "windows" if os.name == "nt" else "android"
    pc = {"id": "pc", "kind": kind, "name": "PC"}
    phone = {"id": "phone", "kind": kind, "name": "Phone"}
    if kind == "android":
        pc["serial"] = "test-pc"
        phone["serial"] = "test-phone"
    config = {
        "schema_version": 1,
        "database": {"url": "sqlite+aiosqlite:///journal.sqlite3"},
        "logging": {"file": None, "console": False},
        "files": {"directory_pairs": "directory_pairs.yaml", "playlist_pairs": "playlist_pairs.yaml"},
        "devices": {"master": "pc", "items": [pc, phone]},
    }
    (directory / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
    pairs = {
        "schema_version": 1,
        "targets": {"pc": str(pc_root), "phone": str(phone_root)},
        "pairs": [
            {
                "id": "root",
                "slot": "music",
                "paths": {"pc": str(pc_root), "phone": str(phone_root)},
            }
        ],
    }
    (directory / "directory_pairs.yaml").write_text(json.dumps(pairs), encoding="utf-8")
    (directory / "playlist_pairs.yaml").write_text(json.dumps({"schema_version": 1, "pairs": []}), encoding="utf-8")
    return directory / "config.yaml"


def test_sync_help_and_invalid_request_create_no_tasks(tmp_path: Path) -> None:
    path = _write_two_local_devices(tmp_path / "runtime")
    migrate(path.parent / "journal.sqlite3")
    assert cli(path, "sync", "run", "--help").returncode == 0
    invalid = cli(path, "sync", "run", "--left-device", "pc", "--right-device", "missing", "--json")
    assert invalid.returncode == 2, invalid.stderr
    assert "unknown device" in invalid.stderr
    with sqlite3.connect(path.parent / "journal.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM task_journal").fetchone() == (0,)
        assert connection.execute("SELECT COUNT(*) FROM full_sync_runs").fetchone() == (0,)


def test_incomplete_playlist_pair_with_create_missing_is_accepted(tmp_path: Path) -> None:
    path = _write_two_local_devices(tmp_path / "runtime")
    config = json.loads(path.read_text(encoding="utf-8"))
    config["playlists"] = {"create_missing": True}
    path.write_text(json.dumps(config), encoding="utf-8")
    pc_root = path.parent / "pc"
    playlist_path = pc_root / "Playlists" / "Mix.m3u8"
    playlist_path.parent.mkdir(parents=True, exist_ok=True)
    playlist_path.write_text("#EXTM3U\n", encoding="utf-8", newline="\n")
    (path.parent / "playlist_pairs.yaml").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "pairs": [
                    {
                        "id": "incomplete",
                        "name": "Mix",
                        "source": "manual",
                        "matched_by": "manual",
                        "refs": {"pc": {"path": str(playlist_path), "name": "Mix"}},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    migrate(path.parent / "journal.sqlite3")
    result = cli(
        path,
        "sync",
        "run",
        "--left-device",
        "pc",
        "--right-device",
        "phone",
        "--confirm-deletes",
        "--json",
    )
    assert result.returncode == 2, result.stderr
    assert "different kinds" in result.stderr
    with sqlite3.connect(path.parent / "journal.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM full_sync_runs").fetchone() == (0,)


def test_old_sync_plan_command_is_rejected(tmp_path: Path) -> None:
    path = _write_two_local_devices(tmp_path / "runtime")
    migrate(path.parent / "journal.sqlite3")
    result = cli(path, "sync", "plan", "--left-device", "pc", "--right-device", "phone")
    assert result.returncode == 2
    assert "invalid choice" in result.stderr
    with sqlite3.connect(path.parent / "journal.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM full_sync_runs").fetchone() == (0,)
        assert connection.execute("SELECT COUNT(*) FROM task_journal").fetchone() == (0,)
