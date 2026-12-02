"""CLI surface for explicit deletion (temporary SQLite only)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from factories.paths import make_location
from factories.task_runtime import cli, migrate, write_config
from factories.tracks import make_track
from syncope.db.database import Database
from syncope.domain.tracks.models import TrackId
from syncope.ui.cli import render
from syncope.ui.cli.commands.deletion import _deletion_exit


def _database(config_path: Path) -> Database:
    return Database(f"sqlite+aiosqlite:///{(config_path.parent / 'journal.sqlite3').as_posix()}")


async def _seed(config_path: Path) -> None:
    database = _database(config_path)
    try:
        location = make_location("pc", str(config_path.parent / "Music" / "Artist" / "song.mp3"))
        track = make_track(track_id=TrackId("seed"), locations=frozenset({location}))
        async with database.unit_of_work() as uow:
            await uow.tracks.add_tracks([track])
            await uow.commit()
    finally:
        await database.close()


def test_catalog_commands_are_registered(tmp_path: Path) -> None:
    config_path = write_config(tmp_path / "runtime")
    catalog_help = cli(config_path, "catalog", "--help")
    assert catalog_help.returncode == 0
    assert "omni-delete" in catalog_help.stdout
    assert "delete-device" in catalog_help.stdout
    assert "delete-db" in catalog_help.stdout
    playlists_help = cli(config_path, "playlists", "--help")
    assert playlists_help.returncode == 0
    assert "delete-device" in playlists_help.stdout
    assert "delete-db" in playlists_help.stdout
    deletion_help = cli(config_path, "deletion", "inspect", "--help")
    assert deletion_help.returncode == 0
    assert "--observe" in deletion_help.stdout


def test_db_only_requires_confirm_and_removes_track(tmp_path: Path) -> None:
    config_path = write_config(tmp_path / "runtime")
    migrate(config_path.parent / "journal.sqlite3")
    asyncio.run(_seed(config_path))

    refused = cli(config_path, "catalog", "delete-db", "seed", "--json")
    assert refused.returncode == 2
    assert "--confirm" in refused.stderr.lower()

    removed = cli(config_path, "catalog", "delete-db", "seed", "--confirm", "--json")
    assert removed.returncode == 0
    payload = json.loads(removed.stdout)
    assert payload == {"kind": "track", "id": "seed", "removed": True}

    repeated = cli(config_path, "catalog", "delete-db", "seed", "--confirm", "--json")
    assert repeated.returncode == 0
    assert json.loads(repeated.stdout)["removed"] is False
    assert cli(config_path, "deletion", "apply", "a" * 32, "--confirm", "--json").returncode == 2


def test_deletion_exit_uses_completion_not_warnings() -> None:
    base = {
        "plan_id": "a" * 32,
        "mode": "omni_track",
        "selected_id": "seed",
        "track_ids": ["seed"],
        "matches": [],
        "warnings": ["catalog_only"],
        "steps": [],
        "complete": True,
    }
    assert _deletion_exit(base) == render.EXIT_OK
    assert _deletion_exit({**base, "complete": False}) == render.EXIT_PARTIAL
