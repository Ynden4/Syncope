"""Temporary migration-backed runtime and subprocess support for slice tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config

from syncope.config.pairs import infer_device_kind

ROOT = Path(__file__).resolve().parents[2]


def migrate(database: Path, revision: str = "head") -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "src/syncope/db/migrations"))
    config.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{database.as_posix()}")
    # Do not let a developer's working database override this temporary URL.
    config.cmd_opts = type("Options", (), {"x": [f"db_url=sqlite+aiosqlite:///{database.as_posix()}"]})()
    command.upgrade(config, revision)
    return config


def write_config(
    directory: Path,
    *,
    enabled: bool = True,
    roots: tuple[Path, ...] | None = None,
    log_file: Path | None = None,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    roots = roots or (directory / "Music",)
    kind = infer_device_kind(str(roots[0])).value
    device: dict[str, object] = {"id": "pc", "kind": kind, "name": "PC", "enabled": enabled}
    if kind == "android":
        device["serial"] = "test-serial"
    config = {
        "schema_version": 1,
        "database": {"url": "sqlite+aiosqlite:///journal.sqlite3"},
        "logging": {"file": None if log_file is None else str(log_file), "console": False},
        "files": {"directory_pairs": "directory_pairs.yaml", "playlist_pairs": "absent-playlists.yaml"},
        "devices": {"master": "pc", "items": [device]},
    }
    path = directory / "config.yaml"
    path.write_text(json.dumps(config), encoding="utf-8")
    pairs = {
        "schema_version": 1,
        "targets": {"pc": str(roots[0])},
        "pairs": [
            {"id": f"root-{index}", "slot": "music", "paths": {"pc": str(root)}} for index, root in enumerate(roots)
        ],
    }
    (directory / "directory_pairs.yaml").write_text(json.dumps(pairs), encoding="utf-8")
    return path


def subprocess_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("SYNCOPE_")}
    env["PYTHONPATH"] = os.pathsep.join(str(path) for path in (ROOT / "src", ROOT / "tests", ROOT))
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def cli(config: Path, *arguments: str, fake: str | None = None) -> subprocess.CompletedProcess[str]:
    module = "factories.task_process" if fake is not None else "syncope"
    prefix = [fake] if fake is not None else []
    return subprocess.run(
        [sys.executable, "-m", module, *prefix, "--config", str(config), *arguments],
        cwd=config.parent,
        env=subprocess_env(),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
    )
