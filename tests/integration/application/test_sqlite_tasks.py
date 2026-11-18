"""Application tasks against migrated file-backed SQLite, without hardware."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path

import pytest
from sqlalchemy import event

from factories.adb import FakeGateway
from factories.application import FakeDevice, FakeProvider, FakeRegistry, locations, make_entry
from factories.task_runtime import migrate, write_config
from syncope.application.dto.tasks import TaskId, TaskState
from syncope.application.tasks.manager import TaskManager
from syncope.bootstrap.runtime import open_runtime
from syncope.db import Database, verify_schema
from syncope.domain.devices.models import DeviceId, DeviceKind, DeviceRoot
from syncope.domain.devices.scan import ScanPhase, ScanProgress, ScanResult
from syncope.infra.adb.android_device import AndroidDevice
from syncope.infra.fs.windows_device import WindowsDevice


@pytest.fixture
def database_path(tmp_path: Path) -> Path:
    path = tmp_path / "journal.sqlite3"
    migrate(path)
    return path


async def test_running_committed_before_io_and_terminal_callback_not_authoritative(database_path: Path) -> None:
    database = Database(f"sqlite+aiosqlite:///{database_path.as_posix()}")
    active: set[int] = set()
    event.listen(database.engine.sync_engine, "begin", lambda connection: active.add(id(connection)))
    event.listen(database.engine.sync_engine, "commit", lambda connection: active.discard(id(connection)))
    event.listen(database.engine.sync_engine, "rollback", lambda connection: active.discard(id(connection)))
    entered = asyncio.Event()
    release = asyncio.Event()

    class ObservedDevice:
        async def full_scan(self, *, on_progress=None) -> ScanResult:
            assert not active, "external I/O must not hold a SQL transaction"
            with sqlite3.connect(database_path) as connection:
                assert connection.execute("SELECT state FROM task_journal").fetchone() == ("running",)
                assert connection.execute("SELECT COUNT(*) FROM task_journal_events").fetchone() == (2,)
            await on_progress(ScanProgress(phase=ScanPhase.COMPLETED, files=1, complete=True))
            entered.set()
            await release.wait()
            return ScanResult(entries=locations("pc", 1))

    provider = FakeProvider()
    provider.devices["pc"] = ObservedDevice()
    manager = TaskManager(database.unit_of_work, FakeRegistry(make_entry()), provider)
    try:
        await verify_schema(database)
        record = await manager.submit_scan(DeviceId("pc"))
        await asyncio.wait_for(entered.wait(), 5)
        assert (await manager.get(record.task_id)).state is TaskState.RUNNING
        release.set()
        outcome = await asyncio.wait_for(manager.await_result(record.task_id), 5)
        assert outcome.record.state is TaskState.SUCCEEDED
        assert outcome.record.progress is not None and outcome.record.progress.files == 1
        assert outcome.record.summary is not None and outcome.record.summary.files == 1
        assert provider.leases[0].closed
        assert [item.sequence for item in await manager.journal(record.task_id)] == [1, 2, 3]
    finally:
        release.set()
        await manager.shutdown()
        await database.close()
    assert not active


async def test_cancellation_is_durable_and_closes_transport(database_path: Path) -> None:
    database = Database(f"sqlite+aiosqlite:///{database_path.as_posix()}")
    entered = asyncio.Event()

    class BlockingDevice(FakeDevice):
        async def full_scan(self, *, on_progress=None) -> ScanResult:
            entered.set()
            return await super().full_scan(on_progress=on_progress)

    device = BlockingDevice(gate=asyncio.Event())
    provider = FakeProvider()
    provider.devices["pc"] = device
    manager = TaskManager(database.unit_of_work, FakeRegistry(make_entry()), provider)
    try:
        record = await manager.submit_scan(DeviceId("pc"))
        await asyncio.wait_for(entered.wait(), 5)
        first = await asyncio.wait_for(manager.request_cancellation(record.task_id), 5)
        assert first.state is TaskState.CANCELLED
        assert await manager.request_cancellation(record.task_id) == first
        assert device.cancelled and provider.leases[0].closed
        assert (await manager.await_result(record.task_id)).result is None
    finally:
        await manager.shutdown()
        await database.close()
    restarted = Database(f"sqlite+aiosqlite:///{database_path.as_posix()}")
    reader = TaskManager(restarted.unit_of_work, FakeRegistry(), FakeProvider())
    try:
        assert (await reader.get(record.task_id)).state is TaskState.CANCELLED
        assert [item.event_type.value for item in await reader.journal(record.task_id)] == [
            "created",
            "started",
            "cancel_requested",
            "cancelled",
        ]
        assert await reader.recover() == ()
    finally:
        await reader.shutdown()
        await restarted.close()


async def test_android_fake_gateway_partial_survives_restart(database_path: Path) -> None:
    configured = "/sdcard/Music"
    physical = "/storage/emulated/0/Music"
    entry = make_entry("phone", kind=DeviceKind.ANDROID, roots=(DeviceRoot(raw=configured, slot="music"),))
    gateway = FakeGateway()
    gateway.add_root(configured, physical)
    gateway.put_file(physical + "/song.mp3", b"music")
    gateway.put_file(physical + "/notes.txt", b"not just audio")
    before = {path: (node.mode, node.data, node.mtime, node.ino) for path, node in gateway.nodes.items()}
    provider = FakeProvider()
    provider.devices["phone"] = AndroidDevice(entry.device, serial="FAKE", gateway=gateway)
    database = Database(f"sqlite+aiosqlite:///{database_path.as_posix()}", busy_timeout=1.0)
    manager = TaskManager(database.unit_of_work, FakeRegistry(entry), provider)
    try:
        record = await manager.submit_scan(entry.device_id)
        outcome = await asyncio.wait_for(manager.await_result(record.task_id), 10)
        assert outcome.record.state is TaskState.SUCCEEDED and outcome.record.complete is False
        assert outcome.result is not None
        assert {item.raw_path for item in outcome.result.entries} == {
            configured + "/song.mp3",
            configured + "/notes.txt",
        }
        assert outcome.record.summary is not None and outcome.record.summary.issues > 0
        assert provider.leases[0].closed
    finally:
        await manager.shutdown()
        await database.close()
    assert {path: (node.mode, node.data, node.mtime, node.ino) for path, node in gateway.nodes.items()} == before
    restarted = Database(f"sqlite+aiosqlite:///{database_path.as_posix()}")
    reader = TaskManager(restarted.unit_of_work, FakeRegistry(), FakeProvider())
    try:
        historical = await reader.await_result(record.task_id)
        assert historical.record.complete is False and historical.result is None
        assert historical.record.summary == outcome.record.summary
    finally:
        await reader.shutdown()
        await restarted.close()
    with sqlite3.connect(database_path) as connection:
        for table in ("tracks", "playlists", "track_locations", "playlist_entries"):
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(task_journal)")}
        assert "entries" not in columns


@pytest.mark.skipif(sys.platform != "win32", reason="Windows filesystem adapter")
@pytest.mark.parametrize("missing", [False, True])
async def test_real_windows_scan_preserves_files(database_path: Path, tmp_path: Path, missing: bool) -> None:
    root = tmp_path / "Music"
    root.mkdir()
    (root / "song.mp3").write_bytes(b"audio")
    (root / "notes.txt").write_bytes(b"text")
    before = {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in root.iterdir()}
    roots = (DeviceRoot(raw=str(root), slot="music"),)
    if missing:
        roots += (DeviceRoot(raw=str(tmp_path / "Missing"), slot="music"),)
    entry = make_entry(roots=roots)
    provider = FakeProvider()
    provider.devices["pc"] = WindowsDevice(entry.device)
    database = Database(f"sqlite+aiosqlite:///{database_path.as_posix()}")
    manager = TaskManager(database.unit_of_work, FakeRegistry(entry), provider, id_factory=lambda: TaskId("windows"))
    try:
        record = await manager.submit_scan(entry.device_id)
        outcome = await asyncio.wait_for(manager.await_result(record.task_id), 10)
        assert outcome.record.state is TaskState.SUCCEEDED
        assert outcome.record.complete is (not missing)
        assert outcome.record.summary is not None and outcome.record.summary.files == 2
        assert outcome.result is not None and len(outcome.result.entries) == 2
        assert (await manager.get(record.task_id)) == outcome.record
    finally:
        await manager.shutdown()
        await database.close()
    assert {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in root.iterdir()} == before


@pytest.mark.usefixtures("isolate_logging")
async def test_runtime_freezes_yaml_and_catalog_does_not_acquire_transport(tmp_path: Path) -> None:
    path = write_config(tmp_path / "runtime")
    await asyncio.to_thread(migrate, path.parent / "journal.sqlite3")
    entered = asyncio.Event()
    release = asyncio.Event()

    class WaitingDevice(FakeDevice):
        async def full_scan(self, *, on_progress=None) -> ScanResult:
            entered.set()
            return await super().full_scan(on_progress=on_progress)

    provider = FakeProvider()
    provider.devices["pc"] = WaitingDevice(gate=release)
    async with open_runtime(config_path=str(path), execute=True, env={}, transports=provider) as runtime:
        cards = await runtime.device_catalog.list_devices()
        assert len(cards) == 1 and cards[0].availability.value == "unknown"
        assert provider.calls == 0
        before = runtime.manager.validate_scan(DeviceId("pc"))
        record = await runtime.manager.submit_scan(DeviceId("pc"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            config = json.loads(path.read_text(encoding="utf-8"))
            config["devices"]["items"][0]["scan_workers"] = 1
            config["devices"]["items"][0]["name"] = "Changed after submit"
            path.write_text(json.dumps(config), encoding="utf-8")
            release.set()
            outcome = await asyncio.wait_for(runtime.manager.await_result(record.task_id), 5)
            assert outcome.record.context.options == before.options
            assert outcome.record.context.device_name == before.name
            assert outcome.record.context.fingerprint == before.fingerprint
        finally:
            release.set()
    assert provider.leases[0].closed
    async with open_runtime(config_path=str(path), env={}, transports=provider) as restarted:
        changed = restarted.manager.validate_scan(DeviceId("pc"))
        assert changed.name == "Changed after submit"
        assert changed.options.workers == 1
        assert changed.fingerprint != before.fingerprint
        assert (await restarted.manager.get(record.task_id)).context.fingerprint == before.fingerprint
