"""Runtime composition smoke test for playlist sync (no device I/O)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from factories.application import FakeProvider
from factories.task_runtime import migrate, write_config
from syncope.bootstrap.runtime import open_runtime


def test_runtime_builds_playlist_sync_service(tmp_path: Path) -> None:
    config_path = write_config(tmp_path / "runtime")
    migrate(config_path.parent / "journal.sqlite3")
    (config_path.parent / "playlist_pairs.yaml").write_text(
        "schema_version: 1\npairs: []\n",
        encoding="utf-8",
    )

    async def run() -> None:
        async with open_runtime(
            config_path=str(config_path),
            env={},
            transports=FakeProvider(),
            with_playlist_sync=True,
        ) as runtime:
            assert runtime.playlist_sync is not None

    asyncio.run(run())


def test_default_runtime_does_not_load_playlist_yaml(tmp_path: Path) -> None:
    config_path = write_config(tmp_path / "runtime")
    migrate(config_path.parent / "journal.sqlite3")
    (config_path.parent / "absent-playlists.yaml").write_text("not: [valid", encoding="utf-8")

    async def run() -> None:
        async with open_runtime(
            config_path=str(config_path),
            env={},
            transports=FakeProvider(),
        ) as runtime:
            assert runtime.playlist_sync is None

    asyncio.run(run())
