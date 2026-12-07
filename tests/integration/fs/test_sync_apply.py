"""Integration apply through a real Windows adapter and a fake Android target."""

from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text

from factories.application import FakeProvider, FakeRegistry, make_entry
from factories.paths import make_canonical, make_location
from factories.task_runtime import migrate
from syncope.application.catalog_sync import SyncExecutor, SyncStepState, compute_plan_fingerprint
from syncope.application.dto.tasks import TaskId
from syncope.db import Database
from syncope.domain.devices.models import DeviceKind, DeviceRoot
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.snapshots.models import DeviceSnapshot, SnapshotResult, SnapshotScopeKind, TrackSnapshot
from syncope.domain.sync.models import (
    FileStructureMode,
    FrozenSyncPlan,
    ResolvedSyncScope,
    SyncAction,
    SyncActionKind,
    SyncSlotScope,
    SyncTopology,
)
from syncope.infra.cache.sync_workspace import CatalogSyncWorkspace
from syncope.infra.fs.windows_device import WindowsDevice

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows adapter integration test")

_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
_FP = "a" * 64


class _FakeAndroid:
    def __init__(self, device) -> None:
        self.device = device
        self.files: dict[str, tuple[bytes, datetime]] = {}
        self.push_calls: list[str] = []

    async def take_snapshot_for(self, locations):
        entries = tuple(
            TrackSnapshot(
                location=location,
                size=len(self.files[location.raw_path][0]),
                modified_at=self.files[location.raw_path][1],
            )
            for location in locations
            if location.raw_path in self.files
        )
        snapshot = DeviceSnapshot(
            device_id=self.device.device_id,
            taken_at=_NOW,
            entries=entries,
            kind=self.device.kind,
            scope=tuple(location.raw_path for location in locations),
            scope_kind=SnapshotScopeKind.LOCATIONS,
            complete=True,
        )
        return SnapshotResult(snapshot=snapshot)

    async def read_slice(self, location, offset: int, size: int) -> bytes:
        return self.files[location.raw_path][0][offset : offset + size]

    async def push(self, local: Path, location: DeviceLocation, expected) -> None:
        self.push_calls.append(location.raw_path)
        data = Path(local).read_bytes()
        assert len(data) == expected.size
        self.files[location.raw_path] = (data, expected.modified_at)


async def test_windows_to_android_copy_is_created_and_verified(tmp_path: Path) -> None:
    database_path = tmp_path / "journal.sqlite3"
    await asyncio.to_thread(migrate, database_path)
    database = Database(f"sqlite+aiosqlite:///{database_path.as_posix()}")
    root = tmp_path / "Music"
    root.mkdir()
    source = root / "song.mp3"
    source.write_bytes(b"sync-data")
    stamp = int(_NOW.timestamp())
    source.touch()
    import os

    os.utime(source, (stamp, stamp))

    pc_entry = make_entry("pc", roots=(DeviceRoot(str(root), "music"),))
    phone_entry = make_entry("phone", kind=DeviceKind.ANDROID)
    assert pc_entry.device is not None and phone_entry.device is not None
    windows = WindowsDevice(pc_entry.device)
    android = _FakeAndroid(phone_entry.device)
    phone_root = phone_entry.roots[0]
    scope = ResolvedSyncScope(
        mode="all",
        slots=(
            SyncSlotScope(
                slot="music",
                left_roots=pc_entry.roots,
                right_roots=phone_entry.roots,
                left_target=pc_entry.roots[0],
                right_target=phone_entry.roots[0],
            ),
        ),
    )
    action = SyncAction(
        kind=SyncActionKind.COPY,
        path=make_canonical("music", "song.mp3"),
        source=make_location("pc", str(source)),
        target=make_location("phone", f"{phone_root.raw}/song.mp3"),
        expected_size=len(b"sync-data"),
        expected_modified_at=_NOW,
    )
    plan = FrozenSyncPlan(
        topology=SyncTopology.MASTER_PC,
        actions=(action,),
        conflicts=(),
        plan_id="c" * 32,
        created_at=_NOW,
        left_device_id=pc_entry.device_id,
        right_device_id=phone_entry.device_id,
        leader_device_id=pc_entry.device_id,
        structure_mode=FileStructureMode.PRESERVE_TREE,
        scope=scope,
        config_fingerprint=_FP,
        left_fingerprint=_FP,
        right_fingerprint=_FP,
        plan_fingerprint="0" * 64,
        observations_complete=True,
    )
    plan = replace(plan, plan_fingerprint=compute_plan_fingerprint(plan))
    async with database.engine.begin() as connection:
        for task_id, kind in (("plan-task", "catalog_sync_plan"), ("apply-task", "catalog_sync_apply")):
            await connection.execute(
                text(
                    "INSERT INTO task_journal (task_id, kind, device_id, state, version, payload_version, "
                    "created_at, updated_at, context) VALUES (:task_id, :kind, 'pc', 'succeeded', 3, 1, "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, '{}')"
                ),
                {"task_id": task_id, "kind": kind},
            )
    async with database.unit_of_work() as uow:
        await uow.sync.save(TaskId("plan-task"), plan)
        await uow.commit()
    async with database.unit_of_work() as uow:
        assert await uow.sync.claim(plan.plan_id, TaskId("apply-task"), 1)
        await uow.commit()

    registry = FakeRegistry(pc_entry, phone_entry)
    provider = FakeProvider()
    provider.devices["pc"] = windows
    provider.devices["phone"] = android
    executor = SyncExecutor(
        registry,
        provider,
        database.unit_of_work,
        workspace_factory=lambda: CatalogSyncWorkspace(tmp_path, max_cache_bytes=1024 * 1024 * 1024),
    )
    result = await executor.execute(plan, task_id=TaskId("apply-task"))

    assert result.error is None and result.completed == 1 and result.complete
    assert android.push_calls == [f"{phone_root.raw}/song.mp3"]
    assert android.files[f"{phone_root.raw}/song.mp3"][0] == b"sync-data"
    async with database.unit_of_work() as uow:
        assert (await uow.sync.list_steps(plan.plan_id))[0].state is SyncStepState.DONE
