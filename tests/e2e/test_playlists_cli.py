"""Playlist CLI end-to-end: import, read-only listing, diagnostics and rescan."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from factories.audio import write_wav
from factories.task_runtime import cli, migrate, write_config

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows filesystem adapter")


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    path = write_config(tmp_path / "runtime")
    root = path.parent / "Music"
    (root / "Album").mkdir(parents=True, exist_ok=True)
    (root / "Lists").mkdir(parents=True, exist_ok=True)
    write_wav(root / "Album" / "one.wav")
    write_wav(root / "Album" / "two.wav")
    migrate(path.parent / "journal.sqlite3")
    return path


def catalog_ids(config: Path) -> dict[str, str]:
    payload = json.loads(cli(config, "catalog", "list", "--json").stdout)
    return {item["filename"]: item["track_id"] for item in payload["items"]}


def write_playlist(config: Path, lines: tuple[str, ...], name: str = "Mix.m3u8") -> Path:
    path = config.parent / "Music" / "Lists" / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_playlist_scan_list_show_and_rescan(config_path: Path) -> None:
    assert cli(config_path, "catalog", "scan", "pc", "--json").returncode == 0
    tracks = catalog_ids(config_path)
    write_playlist(config_path, ("../Album/one.wav", "../Album/two.wav", "../Album/one.wav"))

    scanned = cli(config_path, "playlists", "scan", "pc", "--json")
    assert scanned.returncode == 0, scanned.stderr
    payload = json.loads(scanned.stdout)
    assert payload["kind"] == "playlist_scan" and payload["complete"] is True
    assert payload["summary"]["created"] == 1
    assert payload["summary"]["entries_resolved"] == 3
    assert payload["summary"]["entries_skipped"] == 0

    listed = cli(config_path, "playlists", "list", "--json")
    assert listed.returncode == 0, listed.stderr
    page = json.loads(listed.stdout)
    assert page["next_cursor"] is None
    assert len(page["items"]) == 1
    header = page["items"][0]
    assert header["name"] == "Mix" and header["filename"] == "Mix.m3u8"
    assert header["device_id"] == "pc" and header["format"] == "m3u8"
    assert header["track_count"] == 3 and header["relative_path"] == "Lists/Mix.m3u8"

    shown = cli(config_path, "playlists", "show", header["playlist_id"], "--json")
    assert shown.returncode == 0, shown.stderr
    details = json.loads(shown.stdout)
    assert details["playlist_id"] == header["playlist_id"]
    assert [(item["position"], item["track_id"]) for item in details["entries"]] == [
        (0, tracks["one.wav"]),
        (1, tracks["two.wav"]),
        (2, tracks["one.wav"]),
    ]

    second = cli(config_path, "playlists", "scan", "pc", "--json")
    assert second.returncode == 0, second.stderr
    rescanned = json.loads(second.stdout)
    assert rescanned["summary"]["created"] == 0 and rescanned["summary"]["updated"] == 1
    after = json.loads(cli(config_path, "playlists", "list", "--json").stdout)
    assert [item["playlist_id"] for item in after["items"]] == [header["playlist_id"]]


def test_partial_import_reports_missing_track_and_keeps_resolved_entries(config_path: Path) -> None:
    assert cli(config_path, "catalog", "scan", "pc", "--json").returncode == 0
    write_playlist(config_path, ("../Album/one.wav", "../Album/missing.wav"))

    scanned = cli(config_path, "playlists", "scan", "pc", "--json")
    assert scanned.returncode == 3, scanned.stderr
    payload = json.loads(scanned.stdout)
    assert payload["complete"] is False
    assert payload["summary"]["entries_resolved"] == 1
    assert payload["summary"]["entries_skipped"] == 1
    diagnostic = next(item for item in payload["summary"]["diagnostics"] if item["code"] == "track_not_found")
    assert diagnostic["line"] == 2 and diagnostic["path"].endswith("Mix.m3u8")

    page = json.loads(cli(config_path, "playlists", "list", "--json").stdout)
    assert page["items"][0]["track_count"] == 1


def test_reads_do_not_need_directory_pairs(config_path: Path) -> None:
    assert cli(config_path, "catalog", "scan", "pc", "--json").returncode == 0
    write_playlist(config_path, ("../Album/one.wav",))
    assert cli(config_path, "playlists", "scan", "pc", "--json").returncode == 0
    (config_path.parent / "directory_pairs.yaml").unlink()
    assert cli(config_path, "playlists", "list", "--json").returncode == 0
    playlist_id = json.loads(cli(config_path, "playlists", "list", "--json").stdout)["items"][0]["playlist_id"]
    assert cli(config_path, "playlists", "show", playlist_id, "--json").returncode == 0


def test_pagination_and_unknown_filters(config_path: Path) -> None:
    assert cli(config_path, "catalog", "scan", "pc", "--json").returncode == 0
    for index in range(3):
        write_playlist(config_path, ("../Album/one.wav",), name=f"Mix-{index}.m3u8")
    assert cli(config_path, "playlists", "scan", "pc", "--json").returncode == 0

    first = json.loads(cli(config_path, "playlists", "list", "--limit", "2", "--json").stdout)
    assert len(first["items"]) == 2 and first["next_cursor"] is not None
    second = json.loads(
        cli(config_path, "playlists", "list", "--limit", "2", "--cursor", first["next_cursor"], "--json").stdout
    )
    assert len(second["items"]) == 1 and second["next_cursor"] is None
    assert not {item["playlist_id"] for item in first["items"]} & {
        item["playlist_id"] for item in second["items"]
    }

    unknown = json.loads(cli(config_path, "playlists", "list", "--device", "missing", "--json").stdout)
    assert unknown["items"] == [] and unknown["next_cursor"] is None


def test_invalid_requests_exit_two(config_path: Path) -> None:
    unknown = cli(config_path, "playlists", "show", "missing", "--json")
    assert unknown.returncode == 2
    assert json.loads(unknown.stdout)["error"]["type"] == "UnknownPlaylistError"
    bad_limit = cli(config_path, "playlists", "list", "--limit", "0", "--json")
    assert bad_limit.returncode == 2
    bad_cursor = cli(config_path, "playlists", "list", "--cursor", "not-a-cursor", "--json")
    assert bad_cursor.returncode == 2


def test_enabled_but_unsupported_format_is_diagnosed(config_path: Path) -> None:
    write_playlist(config_path, ("../Album/one.wav",), name="Mix.m3u")
    scanned = cli(config_path, "playlists", "scan", "pc", "--json")
    assert scanned.returncode == 3, scanned.stderr
    payload = json.loads(scanned.stdout)
    assert payload["summary"]["skipped"] == 1
    assert any(item["code"] == "unsupported_format" for item in payload["summary"]["diagnostics"])


def test_non_ascii_playlist_filename_json_stays_utf8(config_path: Path) -> None:
    assert cli(config_path, "catalog", "scan", "pc", "--json").returncode == 0
    filename = "\u1099\u1099\u1099.m3u8"
    write_playlist(config_path, ("../Album/one.wav",), name=filename)
    scanned = cli(config_path, "playlists", "scan", "pc", "--json")
    assert scanned.returncode == 0, scanned.stderr
    payload = json.loads(scanned.stdout)
    assert payload["summary"]["created"] == 1
    listed = cli(config_path, "playlists", "list", "--json")
    assert listed.returncode == 0, listed.stderr
    assert [item["filename"] for item in json.loads(listed.stdout)["items"]] == [filename]
