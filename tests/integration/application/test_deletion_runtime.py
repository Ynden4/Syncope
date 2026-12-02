"""Runtime wiring for explicit deletion (no real device I/O)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from factories.application import FakeProvider
from factories.paths import make_location
from factories.task_runtime import migrate, write_config
from factories.tracks import make_track
from syncope.bootstrap.runtime import open_runtime
from syncope.domain.tracks.models import TrackId


def test_runtime_builds_deletion_and_db_only_removes(tmp_path: Path) -> None:
    config_path = write_config(tmp_path / "runtime")
    migrate(config_path.parent / "journal.sqlite3")

    async def run() -> None:
        async with open_runtime(
            config_path=str(config_path),
            env={},
            transports=FakeProvider(),
            with_deletion=True,
        ) as runtime:
            assert runtime.deletion is not None
            location = make_location("pc", str(config_path.parent / "Music" / "Artist" / "song.mp3"))
            track = make_track(track_id=TrackId("seed"), locations=frozenset({location}))
            async with runtime.database.unit_of_work() as uow:
                await uow.tracks.add_tracks([track])
                await uow.commit()
            result = await runtime.deletion.delete_track_db(TrackId("seed"), confirmed=True)
            assert result["removed"] is True

        async with open_runtime(
            config_path=str(config_path),
            env={},
            transports=FakeProvider(),
            with_devices=False,
            with_deletion=True,
            execute=True,
        ) as runtime:
            assert runtime.deletion is not None
            result = await runtime.deletion.delete_track_db(TrackId("seed"), confirmed=True)
            assert result["removed"] is False

    asyncio.run(run())
