"""Foreground CLI subprocesses use only disposable config, roots and SQLite."""

from __future__ import annotations

import json
import os
import queue
import signal
import sqlite3
import subprocess
import sys
import threading
from contextlib import suppress
from pathlib import Path

import pytest

from factories.task_runtime import cli, migrate, subprocess_env, write_config
from syncope.infra.proc.ownership import FileExecutorOwnership, lock_path_for_url


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    path = write_config(tmp_path / "runtime")
    migrate(path.parent / "journal.sqlite3")
    return path


@pytest.mark.parametrize("mode,code,complete", [("complete", 0, True), ("partial", 3, False)])
def test_fake_scan_json_and_restart_history(config_path: Path, mode: str, code: int, complete: bool) -> None:
    scanned = cli(config_path, "scan", "pc", "--json", fake=mode)
    assert scanned.returncode == code, scanned.stderr
    payload = json.loads(scanned.stdout)
    assert payload["state"] == "succeeded" and payload["complete"] is complete
    assert payload["summary"]["files"] == 2 and payload["progress"]["files"] == 2
    assert "task " + payload["task_id"] in scanned.stderr
    assert "entries" not in payload and "telegram" not in scanned.stdout.lower()
    if not complete:
        assert payload["summary"]["issues"] == 1
        assert "\\n" in payload["summary"]["diagnostics"][0]["message"]

    # Remove the device and auxiliary files; history must not depend on them.
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["devices"] = {
        "master": "replacement",
        "items": [{"id": "replacement", "kind": "windows", "name": "Replacement", "enabled": True}],
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")
    (config_path.parent / "directory_pairs.yaml").unlink()
    shown = cli(config_path, "tasks", "show", payload["task_id"], "--json")
    assert shown.returncode == 0, shown.stderr
    assert json.loads(shown.stdout) == payload
    listed = cli(config_path, "tasks", "list", "--state", "succeeded", "--limit", "1", "--json")
    assert listed.returncode == 0, listed.stderr
    assert [item["task_id"] for item in json.loads(listed.stdout)["items"]] == [payload["task_id"]]
    journal = cli(config_path, "tasks", "journal", payload["task_id"], "--after-sequence", "1", "--json")
    assert journal.returncode == 0, journal.stderr
    assert [item["sequence"] for item in json.loads(journal.stdout)["events"]] == [2, 3]
    with sqlite3.connect(config_path.parent / "journal.sqlite3") as connection:
        for table in ("tracks", "playlists", "track_locations", "playlist_entries"):
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)


def test_cli_writes_runtime_and_task_lifecycle_log(tmp_path: Path) -> None:
    log_file = tmp_path / "logs" / "syncope.log"
    path = write_config(tmp_path / "runtime", log_file=log_file)
    migrate(path.parent / "journal.sqlite3")
    result = cli(path, "scan", "pc", "--json", fake="complete")
    assert result.returncode == 0, result.stderr
    task_id = json.loads(result.stdout)["task_id"]
    text = log_file.read_text(encoding="utf-8")
    expected = [
        "runtime started",
        f"task submitted id={task_id} kind=device_scan device=pc",
        f"task started id={task_id} kind=device_scan",
        f"task finished id={task_id} kind=device_scan state=succeeded",
        "runtime closing",
    ]
    positions = [text.index(item) for item in expected]
    assert positions == sorted(positions)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows filesystem adapter")
@pytest.mark.parametrize("missing,code", [(False, 0), (True, 3)])
def test_real_cli_windows_temporary_roots(tmp_path: Path, missing: bool, code: int) -> None:
    root = tmp_path / "Music"
    root.mkdir()
    (root / "audio.mp3").write_bytes(b"song")
    (root / "document.txt").write_bytes(b"not filtered")
    roots = (root, tmp_path / "Missing") if missing else (root,)
    path = write_config(tmp_path / "runtime", roots=roots)
    migrate(path.parent / "journal.sqlite3")
    before = {item.name: (item.read_bytes(), item.stat().st_mtime_ns) for item in root.iterdir()}
    result = cli(path, "scan", "pc", "--json")
    assert result.returncode == code, result.stderr
    payload = json.loads(result.stdout)
    assert payload["state"] == "succeeded"
    assert payload["complete"] is (not missing)
    assert payload["summary"]["files"] == 2
    assert {item.name: (item.read_bytes(), item.stat().st_mtime_ns) for item in root.iterdir()} == before


def test_invalid_requests_create_no_tasks(config_path: Path) -> None:
    unknown = cli(config_path, "scan", "missing", "--json", fake="complete")
    assert unknown.returncode == 2, unknown.stderr
    assert "unknown device" in unknown.stderr
    assert json.loads(unknown.stdout)["error"]["type"] == "UnknownDeviceError"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["devices"]["items"][0]["enabled"] = False
    config["devices"]["items"].append({"id": "other", "kind": "windows", "name": "Other", "enabled": True})
    config["devices"]["master"] = "other"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    disabled = cli(config_path, "scan", "pc", "--json", fake="complete")
    assert disabled.returncode == 2 and "disabled" in disabled.stderr
    with sqlite3.connect(config_path.parent / "journal.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM task_journal").fetchone() == (0,)


def test_unmigrated_schema_refused_without_auto_creation(tmp_path: Path) -> None:
    path = write_config(tmp_path / "runtime")
    result = cli(path, "tasks", "list", "--json")
    assert result.returncode == 4, result.stderr
    assert "alembic" in result.stderr.lower()
    with sqlite3.connect(path.parent / "journal.sqlite3") as connection:
        assert connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []


def test_live_owner_busy_reads_and_death_recovery(config_path: Path) -> None:
    process = subprocess.Popen(
        [sys.executable, "-m", "factories.task_process", "hold", "--config", str(config_path), "scan", "pc", "--json"],
        cwd=config_path.parent,
        env=subprocess_env(),
        text=True,
        encoding="utf-8",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    ready: queue.Queue[str] = queue.Queue()

    def read_stderr() -> None:
        assert process.stderr is not None
        for line in process.stderr:
            if "TRANSPORT_READY" in line:
                ready.put(line)
                return
        ready.put("owner exited before transport: " + str(process.poll()))

    reader = threading.Thread(target=read_stderr, daemon=True)
    reader.start()
    owner_pid: int | None = None
    try:
        handshake = ready.get(timeout=15)
        assert "TRANSPORT_READY" in handshake
        owner_pid = int(handshake.split()[-1])
        database = config_path.parent / "journal.sqlite3"
        with sqlite3.connect(database) as connection:
            task_id, state = connection.execute("SELECT task_id, state FROM task_journal").fetchone()
            assert state == "running"
        blocked = cli(config_path, "scan", "pc", "--json", fake="complete")
        assert blocked.returncode == 5 and "another executor" in blocked.stderr
        assert json.loads(blocked.stdout)["error"]["type"] == "ExecutorBusyError"
        shown = cli(config_path, "tasks", "show", task_id, "--json")
        assert shown.returncode == 0, shown.stderr
        assert json.loads(shown.stdout)["state"] == "running"
        with sqlite3.connect(database) as connection:
            assert connection.execute("SELECT COUNT(*) FROM task_journal").fetchone() == (1,)
            assert connection.execute("SELECT COUNT(*) FROM task_journal_events").fetchone() == (2,)
        # uv's Windows venv launcher can have a different PID from Python.
        os.kill(owner_pid, signal.SIGTERM)
        process.wait(timeout=10)
        lock_path = lock_path_for_url(f"sqlite+aiosqlite:///{database.as_posix()}")
        assert lock_path is not None and lock_path.exists()
        ownership = FileExecutorOwnership(lock_path)
        ownership.acquire()  # OS death releases the lock even though the sidecar remains.
        ownership.release()
        # Reads after death still do not run recovery.
        stale = cli(config_path, "tasks", "show", task_id, "--json")
        assert stale.returncode == 0 and json.loads(stale.stdout)["state"] == "running"
        for _ in range(2):
            next_scan = cli(config_path, "scan", "pc", "--json", fake="complete")
            assert next_scan.returncode == 0, next_scan.stderr
            assert json.loads(next_scan.stdout)["task_id"] != task_id
        interrupted = cli(config_path, "tasks", "show", task_id, "--json")
        assert interrupted.returncode == 0, interrupted.stderr
        payload = json.loads(interrupted.stdout)
        assert payload["state"] == "interrupted" and payload["error"]["code"] == "executor_lost"
        events = cli(config_path, "tasks", "journal", task_id, "--json")
        assert events.returncode == 0, events.stderr
        assert [item["type"] for item in json.loads(events.stdout)["events"]] == ["created", "started", "interrupted"]
    finally:
        if process.poll() is None:
            if owner_pid is not None:
                with suppress(OSError):
                    os.kill(owner_pid, signal.SIGTERM)
            process.kill()
        process.wait(timeout=10)
        reader.join(timeout=5)
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()
