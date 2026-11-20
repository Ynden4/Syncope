"""Catalog CLI end-to-end: scan, idempotent rescan and read-only commands."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

from factories.audio import write_flac, write_wav
from factories.task_runtime import cli, migrate, write_config

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows filesystem adapter")


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    path = write_config(tmp_path / "runtime")
    root = path.parent / "Music"
    root.mkdir(parents=True, exist_ok=True)
    write_wav(root / "tone.wav")
    (root / "notes.txt").write_text("not audio", encoding="utf-8")
    migrate(path.parent / "journal.sqlite3")
    return path


def test_catalog_scan_is_idempotent_and_read_commands_use_facts(config_path: Path) -> None:
    first = cli(config_path, "catalog", "scan", "pc", "--json")
    assert first.returncode == 0, first.stderr
    payload = json.loads(first.stdout)
    assert payload["kind"] == "catalog_scan" and payload["complete"] is True
    assert payload["summary"]["created"] == 1 and payload["summary"]["scanned"] == 2

    listed = cli(config_path, "catalog", "list", "--json")
    assert listed.returncode == 0, listed.stderr
    page = json.loads(listed.stdout)
    assert page["catalog_task"]["task_id"] == payload["task_id"]
    assert len(page["items"]) == 1
    track = page["items"][0]
    assert track["filename"] == "tone.wav"
    assert track["hash_availability"]["fast"] is True
    assert track["locations"][0]["observation"]["size"] > 0
    assert track["locations"][0]["observation"]["source_task_id"] == payload["task_id"]

    searched = cli(config_path, "catalog", "search", "tone", "--json")
    assert searched.returncode == 0, searched.stderr
    assert [item["track_id"] for item in json.loads(searched.stdout)["items"]] == [track["track_id"]]
    missing = cli(config_path, "catalog", "search", "absent", "--json")
    assert missing.returncode == 0 and json.loads(missing.stdout)["items"] == []

    shown = cli(config_path, "catalog", "show", track["track_id"], "--json")
    assert shown.returncode == 0, shown.stderr
    assert json.loads(shown.stdout)["track_id"] == track["track_id"]

    second = cli(config_path, "catalog", "scan", "pc", "--json")
    assert second.returncode == 0, second.stderr
    rescanned = json.loads(second.stdout)
    assert rescanned["summary"]["created"] == 0 and rescanned["summary"]["updated"] == 1
    after = json.loads(cli(config_path, "catalog", "list", "--json").stdout)
    assert [item["track_id"] for item in after["items"]] == [track["track_id"]]


def test_read_commands_do_not_need_directory_pairs(config_path: Path) -> None:
    assert cli(config_path, "catalog", "scan", "pc", "--json").returncode == 0
    (config_path.parent / "directory_pairs.yaml").unlink()
    listed = cli(config_path, "catalog", "list", "--json")
    assert listed.returncode == 0, listed.stderr


def test_catalog_invalid_requests_exit_two(config_path: Path) -> None:
    unknown = cli(config_path, "catalog", "show", "missing", "--json")
    assert unknown.returncode == 2
    assert json.loads(unknown.stdout)["error"]["type"] == "UnknownTrackError"
    bad_limit = cli(config_path, "catalog", "list", "--limit", "0", "--json")
    assert bad_limit.returncode == 2
    bad_cursor = cli(config_path, "catalog", "list", "--cursor", "not-a-cursor", "--json")
    assert bad_cursor.returncode == 2


def test_partial_rescan_keeps_existing_tracks(config_path: Path) -> None:
    assert cli(config_path, "catalog", "scan", "pc", "--json").returncode == 0
    shutil.rmtree(config_path.parent / "Music")
    missing = config_path.parent / "Missing"
    path = write_config(config_path.parent, roots=(missing,))
    result = cli(path, "catalog", "scan", "pc", "--json")
    assert result.returncode == 3, result.stderr
    payload = json.loads(result.stdout)
    assert payload["complete"] is False and payload["summary"]["scanned"] == 0
    listed = cli(path, "catalog", "list", "--json")
    assert listed.returncode == 0 and len(json.loads(listed.stdout)["items"]) == 1


def test_lenient_raw_tags_are_visible_in_show(config_path: Path) -> None:
    data = json.loads(config_path.read_text(encoding="utf-8"))
    data["library"] = {"catalog": {"tag_mode": "lenient"}}
    config_path.write_text(json.dumps(data), encoding="utf-8")
    write_flac(
        config_path.parent / "Music" / "tagged.flac",
        comments=("artist=Artist", "title=Title", "genre=Rock"),
    )

    scanned = cli(config_path, "catalog", "scan", "pc", "--json")
    assert scanned.returncode == 0, scanned.stderr
    page = json.loads(cli(config_path, "catalog", "list", "--json").stdout)
    track = next(item for item in page["items"] if item["filename"] == "tagged.flac")
    assert track["raw_tags"] == {"artist": ["Artist"], "title": ["Title"], "genre": ["Rock"]}

    shown = cli(config_path, "catalog", "show", track["track_id"], "--json")
    assert shown.returncode == 0, shown.stderr
    assert json.loads(shown.stdout)["raw_tags"]["genre"] == ["Rock"]

    plain = cli(config_path, "catalog", "show", track["track_id"])
    assert plain.returncode == 0, plain.stderr
    assert "raw_tags:" in plain.stdout and "genre=Rock" in plain.stdout
