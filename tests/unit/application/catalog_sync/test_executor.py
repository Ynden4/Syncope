"""Create-only executor: precheck, CAS ledger and no-retry semantics."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from sqlalchemy import text

from factories.application import FakeProvider, FakeRegistry, make_entry
from syncope.application.catalog_sync import SyncExecutor, SyncStep, SyncStepState, compute_plan_fingerprint
from syncope.application.dto.tasks import TaskId
from syncope.db.database import Database
from syncope.domain.devices.models import DeviceKind
from syncope.domain.paths.models import CanonicalPath, DeviceLocation, RelativePath
from syncope.domain.snapshots.models import (
    DeviceSnapshot,
    SnapshotResult,
    SnapshotScopeKind,
    TrackSnapshot,
)
from syncope.domain.sync.models import (
    FileEvidence,
    FileStructureMode,
    FrozenSyncPlan,
    ResolvedSyncScope,
    SyncAction,
    SyncActionKind,
    SyncConflict,
    SyncSlotScope,
    SyncTopology,
)
from syncope.infra.adb.errors import AdbUncertainMutationError
from syncope.infra.cache.sync_workspace import CatalogSyncWorkspace

_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
_FP = "a" * 64


class _FakeDevice:
    def __init__(self, device, files: dict[str, tuple[bytes, datetime]] | None = None) -> None:
        self.device = device
        self.files = files or {}
        self.push_calls: list[str] = []
        self.pull_calls: list[str] = []
        self.read_slices: list[str] = []
        self.after_push: Callable[[], None] | None = None
        self.fail_push: Exception | None = None
        self.fail_after_write: Exception | None = None
        self.short_read = False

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
        self.read_slices.append(location.raw_path)
        if self.short_read:
            return b""
        return self.files[location.raw_path][0][offset : offset + size]

    async def push(self, local: Path, location, expected) -> None:
        self.push_calls.append(location.raw_path)
        if self.fail_push is not None:
            raise self.fail_push
        data = Path(local).read_bytes() if Path(local).exists() else b"1234"
        if len(data) != expected.size:
            raise AssertionError("unexpected push size")
        self.files[location.raw_path] = (data, expected.modified_at)
        if self.after_push is not None:
            self.after_push()
        if self.fail_after_write is not None:
            raise self.fail_after_write

    async def pull(self, location, local: Path, expected) -> None:
        self.pull_calls.append(location.raw_path)
        data, _mtime = self.files[location.raw_path]
        Path(local).write_bytes(data)
        Path(local).touch()


def _plan(*, two_actions: bool = False) -> FrozenSyncPlan:
    pc = make_entry("pc")
    phone = make_entry("phone", kind=DeviceKind.ANDROID)
    assert pc.device is not None and phone.device is not None
    scope = ResolvedSyncScope(
        mode="all",
        slots=(
            SyncSlotScope(
                slot="music",
                left_roots=pc.roots,
                right_roots=phone.roots,
                left_target=pc.target_root,
                right_target=phone.target_root,
            ),
        ),
    )

    def action(name: str, data: bytes = b"1234") -> SyncAction:
        return SyncAction(
            kind=SyncActionKind.COPY,
            path=CanonicalPath("music", RelativePath(PurePosixPath(name))),
            source=DeviceLocation(pc.device_id, rf"C:\Music\{name.replace('/', chr(92))}"),
            target=DeviceLocation(phone.device_id, f"/storage/emulated/0/Music/{name}"),
            expected_size=len(data),
            expected_modified_at=_NOW,
        )

    actions = (action("a.mp3"), action("b.mp3")) if two_actions else (action("a.mp3"),)
    plan = FrozenSyncPlan(
        topology=SyncTopology.MASTER_PC,
        actions=actions,
        conflicts=(),
        plan_id="c" * 32,
        created_at=_NOW,
        left_device_id=pc.device_id,
        right_device_id=phone.device_id,
        leader_device_id=pc.device_id,
        structure_mode=FileStructureMode.PRESERVE_TREE,
        scope=scope,
        config_fingerprint=_FP,
        left_fingerprint=_FP,
        right_fingerprint=_FP,
        plan_fingerprint="0" * 64,
        observations_complete=True,
    )
    return replace(plan, plan_fingerprint=compute_plan_fingerprint(plan))


async def _prepared(database: Database, plan: FrozenSyncPlan, pc_device, phone_device):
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
        assert await uow.sync.claim(plan.plan_id, TaskId("apply-task"), len(plan.actions))
        await uow.commit()
    registry = FakeRegistry(make_entry("pc"), make_entry("phone", kind=DeviceKind.ANDROID))
    provider = FakeProvider()
    provider.devices["pc"] = pc_device
    provider.devices["phone"] = phone_device
    return registry, provider


async def test_target_collision_fails_first_action_without_mutation(database: Database, tmp_path) -> None:
    plan = _plan()
    pc = make_entry("pc")
    phone = make_entry("phone", kind=DeviceKind.ANDROID)
    assert pc.device is not None and phone.device is not None
    pc_device = _FakeDevice(pc.device, {r"C:\Music\a.mp3": (b"1234", _NOW)})
    phone_device = _FakeDevice(phone.device, {"/storage/emulated/0/Music/a.mp3": (b"1234", _NOW)})
    registry, provider = await _prepared(database, plan, pc_device, phone_device)
    executor = SyncExecutor(
        registry,
        provider,
        database.unit_of_work,
        workspace_factory=lambda: CatalogSyncWorkspace(tmp_path, max_cache_bytes=1024 * 1024 * 1024),
    )

    result = await executor.execute(plan, task_id=TaskId("apply-task"))

    assert result.error is not None and result.error.code == "sync_target_exists"
    assert result.completed == 0 and result.failed == 1 and result.pending == 0
    assert result.requires_new_plan
    assert pc_device.push_calls == [] and phone_device.push_calls == []
    async with database.unit_of_work() as uow:
        assert (await uow.sync.list_steps(plan.plan_id))[0].state is SyncStepState.FAILED


async def test_later_target_collision_does_not_undo_first_copy(database: Database, tmp_path) -> None:
    plan = _plan(two_actions=True)
    pc = make_entry("pc")
    phone = make_entry("phone", kind=DeviceKind.ANDROID)
    assert pc.device is not None and phone.device is not None
    pc_device = _FakeDevice(
        pc.device,
        {r"C:\Music\a.mp3": (b"1234", _NOW), r"C:\Music\b.mp3": (b"1234", _NOW)},
    )
    phone_device = _FakeDevice(phone.device, {"/storage/emulated/0/Music/b.mp3": (b"1234", _NOW)})
    registry, provider = await _prepared(database, plan, pc_device, phone_device)
    executor = SyncExecutor(
        registry,
        provider,
        database.unit_of_work,
        workspace_factory=lambda: CatalogSyncWorkspace(tmp_path, max_cache_bytes=1024 * 1024 * 1024),
    )

    result = await executor.execute(plan, task_id=TaskId("apply-task"))

    assert result.error is not None and result.error.code == "sync_target_exists"
    assert result.completed == 1 and result.failed == 1 and result.pending == 0
    assert result.requires_new_plan
    assert phone_device.push_calls == ["/storage/emulated/0/Music/a.mp3"]
    async with database.unit_of_work() as uow:
        states = [step.state for step in await uow.sync.list_steps(plan.plan_id)]
        assert states == [SyncStepState.DONE, SyncStepState.FAILED]


async def test_postcheck_checks_target_facts_without_source_hash(database: Database, tmp_path) -> None:
    digest = hashlib.sha256(b"1234").hexdigest()
    base = _plan()
    action = replace(base.actions[0], expected_sha256=digest)
    plan = replace(base, actions=(action,))
    plan = replace(plan, plan_fingerprint=compute_plan_fingerprint(plan))
    pc = make_entry("pc")
    phone = make_entry("phone", kind=DeviceKind.ANDROID)
    assert pc.device is not None and phone.device is not None
    pc_device = _FakeDevice(pc.device, {r"C:\Music\a.mp3": (b"1234", _NOW)})
    phone_device = _FakeDevice(phone.device, {})
    phone_device.after_push = lambda: pc_device.files.__setitem__(r"C:\Music\a.mp3", (b"changed after copy", _NOW))
    registry, provider = await _prepared(database, plan, pc_device, phone_device)
    executor = SyncExecutor(
        registry,
        provider,
        database.unit_of_work,
        workspace_factory=lambda: CatalogSyncWorkspace(tmp_path, max_cache_bytes=1024 * 1024 * 1024),
    )

    result = await executor.execute(plan, task_id=TaskId("apply-task"))

    assert result.error is None and result.completed == 1 and result.complete
    assert pc_device.read_slices == [r"C:\Music\a.mp3"]
    assert phone_device.read_slices == ["/storage/emulated/0/Music/a.mp3"]
    assert phone_device.files["/storage/emulated/0/Music/a.mp3"][0] == b"1234"


async def test_delete_action_remains_non_executable(database: Database) -> None:
    plan = _plan()
    pc = make_entry("pc")
    phone = make_entry("phone", kind=DeviceKind.ANDROID)
    assert pc.device is not None and phone.device is not None
    pc_device = _FakeDevice(pc.device, {r"C:\Music\a.mp3": (b"1234", _NOW)})
    phone_device = _FakeDevice(phone.device, {})
    registry, provider = await _prepared(database, plan, pc_device, phone_device)
    executor = SyncExecutor(registry, provider, database.unit_of_work)
    delete_action = SyncAction(
        kind=SyncActionKind.DELETE,
        path=plan.actions[0].path,
        target=plan.actions[0].target,
        expected_size=4,
        expected_modified_at=_NOW,
    )
    object.__setattr__(plan, "actions", (delete_action,))
    steps = [SyncStep(action) for action in plan.actions]

    error = await executor._validate_plan(plan, steps)

    assert error is not None and error.code == "sync_plan_invalid"
    assert [step.state for step in steps] == [SyncStepState.PENDING]
    assert pc_device.push_calls == [] and phone_device.push_calls == []
    async with database.unit_of_work() as uow:
        assert [step.state for step in await uow.sync.list_steps(plan.plan_id)] == [SyncStepState.PENDING]


async def test_successful_apply_transitions_done(database: Database, tmp_path) -> None:
    plan = _plan()
    pc = make_entry("pc")
    phone = make_entry("phone", kind=DeviceKind.ANDROID)
    assert pc.device is not None and phone.device is not None
    pc_device = _FakeDevice(pc.device, {r"C:\Music\a.mp3": (b"1234", _NOW)})
    phone_device = _FakeDevice(phone.device, {})
    registry, provider = await _prepared(database, plan, pc_device, phone_device)
    executor = SyncExecutor(
        registry,
        provider,
        database.unit_of_work,
        workspace_factory=lambda: CatalogSyncWorkspace(tmp_path, max_cache_bytes=1024 * 1024 * 1024),
    )

    result = await executor.execute(plan, task_id=TaskId("apply-task"))

    assert result.error is None and result.completed == 1 and result.complete
    assert phone_device.push_calls == ["/storage/emulated/0/Music/a.mp3"]
    async with database.unit_of_work() as uow:
        assert (await uow.sync.list_steps(plan.plan_id))[0].state is SyncStepState.DONE


async def test_uncertain_push_stops_before_the_next_pending_step(database: Database, tmp_path) -> None:
    plan = _plan(two_actions=True)
    pc = make_entry("pc")
    phone = make_entry("phone", kind=DeviceKind.ANDROID)
    assert pc.device is not None and phone.device is not None
    pc_device = _FakeDevice(
        pc.device,
        {r"C:\Music\a.mp3": (b"1234", _NOW), r"C:\Music\b.mp3": (b"1234", _NOW)},
    )
    phone_device = _FakeDevice(phone.device, {})
    phone_device.fail_after_write = AdbUncertainMutationError(
        "write uncertain", operation="push", path="x", stage="publish"
    )
    registry, provider = await _prepared(database, plan, pc_device, phone_device)
    executor = SyncExecutor(
        registry,
        provider,
        database.unit_of_work,
        workspace_factory=lambda: CatalogSyncWorkspace(tmp_path, max_cache_bytes=1024 * 1024 * 1024),
    )

    result = await executor.execute(plan, task_id=TaskId("apply-task"))

    assert result.uncertain == 1 and result.pending == 1 and result.completed == 0
    assert result.requires_new_plan and result.error is not None
    async with database.unit_of_work() as uow:
        states = [step.state for step in await uow.sync.list_steps(plan.plan_id)]
        assert states == [SyncStepState.UNCERTAIN, SyncStepState.PENDING]


async def test_source_change_blocks_before_any_mutation(database: Database, tmp_path) -> None:
    plan = _plan()
    pc = make_entry("pc")
    phone = make_entry("phone", kind=DeviceKind.ANDROID)
    assert pc.device is not None and phone.device is not None
    pc_device = _FakeDevice(pc.device, {r"C:\Music\a.mp3": (b"different", _NOW)})
    phone_device = _FakeDevice(phone.device, {})
    registry, provider = await _prepared(database, plan, pc_device, phone_device)
    executor = SyncExecutor(
        registry,
        provider,
        database.unit_of_work,
        workspace_factory=lambda: CatalogSyncWorkspace(tmp_path, max_cache_bytes=1024 * 1024 * 1024),
    )

    result = await executor.execute(plan, task_id=TaskId("apply-task"))

    assert result.error is not None and result.error.code == "sync_source_changed"
    assert phone_device.push_calls == []


async def test_android_to_windows_pull_then_push(database: Database, tmp_path) -> None:
    plan = _plan()
    pc = make_entry("pc")
    phone = make_entry("phone", kind=DeviceKind.ANDROID)
    assert pc.device is not None and phone.device is not None
    pc_device = _FakeDevice(pc.device, {})
    phone_device = _FakeDevice(phone.device, {"/storage/emulated/0/Music/a.mp3": (b"1234", _NOW)})
    registry, provider = await _prepared(database, plan, pc_device, phone_device)
    executor = SyncExecutor(
        registry,
        provider,
        database.unit_of_work,
        workspace_factory=lambda: CatalogSyncWorkspace(tmp_path, max_cache_bytes=1024 * 1024 * 1024),
    )

    # Reverse the plan direction: Android is the source and Windows the target.
    reverse = replace(
        plan,
        plan_id="d" * 32,
        topology=SyncTopology.MASTER_ANDROID,
        leader_device_id=plan.right_device_id,
        actions=tuple(replace(action, source=action.target, target=action.source) for action in plan.actions),
    )
    reverse = replace(reverse, plan_fingerprint=compute_plan_fingerprint(reverse))
    async with database.engine.begin() as connection:
        for task_id, kind in (("plan-task-2", "catalog_sync_plan"), ("apply-task-2", "catalog_sync_apply")):
            await connection.execute(
                text(
                    "INSERT INTO task_journal (task_id, kind, device_id, state, version, payload_version, "
                    "created_at, updated_at, context) VALUES (:task_id, :kind, 'pc', 'succeeded', 3, 1, "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, '{}')"
                ),
                {"task_id": task_id, "kind": kind},
            )
    async with database.unit_of_work() as uow:
        await uow.sync.save(TaskId("plan-task-2"), reverse)
        await uow.commit()
    async with database.unit_of_work() as uow:
        assert await uow.sync.claim(reverse.plan_id, TaskId("apply-task-2"), len(reverse.actions))
        await uow.commit()

    result = await executor.execute(reverse, task_id=TaskId("apply-task-2"))

    assert result.error is None and result.completed == 1
    assert phone_device.pull_calls == ["/storage/emulated/0/Music/a.mp3"]
    assert pc_device.push_calls == [r"C:\Music\a.mp3"]


async def test_local_conflict_does_not_block_an_independent_copy(database: Database, tmp_path) -> None:
    plan = _plan()
    conflict = SyncConflict(
        path=CanonicalPath("music", RelativePath(PurePosixPath("conflict.mp3"))),
        left=plan.left_device_id,
        right=plan.right_device_id,
        left_evidence=(FileEvidence(DeviceLocation(plan.left_device_id, r"C:\Music\conflict.mp3"), 4, _NOW),),
        reason="occupied_target",
        resolution="unresolved",
    )
    plan = replace(plan, conflicts=(conflict,))
    plan = replace(plan, plan_fingerprint=compute_plan_fingerprint(plan))
    pc = make_entry("pc")
    phone = make_entry("phone", kind=DeviceKind.ANDROID)
    assert pc.device is not None and phone.device is not None
    pc_device = _FakeDevice(pc.device, {r"C:\Music\a.mp3": (b"1234", _NOW)})
    phone_device = _FakeDevice(phone.device, {})
    registry, provider = await _prepared(database, plan, pc_device, phone_device)
    executor = SyncExecutor(
        registry,
        provider,
        database.unit_of_work,
        workspace_factory=lambda: CatalogSyncWorkspace(tmp_path, max_cache_bytes=1024 * 1024 * 1024),
    )

    result = await executor.execute(plan, task_id=TaskId("apply-task"))

    assert result.error is None and result.completed == 1 and result.complete
    assert phone_device.push_calls == ["/storage/emulated/0/Music/a.mp3"]


class _RecordingWorkspace:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.max_cache_bytes = 1024 * 1024 * 1024
        self.starts = 0
        self.cleanups = 0
        self.closes = 0
        self.staging: list[str] = []
        self.reserved: list[int] = []
        self.released: list[int] = []
        self.discarded: list[Path] = []
        self.validated: list[tuple[Path, ...]] = []

    async def start(self) -> None:
        self.starts += 1
        self.root.mkdir(parents=True, exist_ok=True)

    def new_staging_path(self, raw_path: str) -> Path:
        self.staging.append(raw_path)
        return self.root / f"stage-{len(self.staging)}"

    async def reserve(self, size: int) -> None:
        self.reserved.append(size)

    async def release(self, size: int) -> None:
        self.released.append(size)

    def discard(self, path: Path) -> None:
        self.discarded.append(path)
        path.unlink(missing_ok=True)

    async def close(self) -> None:
        self.closes += 1

    async def cleanup_orphan_runs(self) -> int:
        self.cleanups += 1
        return 0

    def ensure_outside_roots(self, managed_roots: tuple[Path, ...]) -> None:
        self.validated.append(managed_roots)


async def test_executor_uses_only_the_workspace_port_on_success(database: Database, tmp_path) -> None:
    plan = _plan()
    pc = make_entry("pc")
    phone = make_entry("phone", kind=DeviceKind.ANDROID)
    assert pc.device is not None and phone.device is not None
    pc_device = _FakeDevice(pc.device, {r"C:\Music\a.mp3": (b"1234", _NOW)})
    phone_device = _FakeDevice(phone.device, {})
    registry, provider = await _prepared(database, plan, pc_device, phone_device)
    workspace = _RecordingWorkspace(tmp_path)
    created: list[_RecordingWorkspace] = []

    def factory() -> _RecordingWorkspace:
        created.append(workspace)
        return workspace

    executor = SyncExecutor(registry, provider, database.unit_of_work, workspace_factory=factory)

    result = await executor.execute(plan, task_id=TaskId("apply-task"))

    assert result.error is None and result.completed == 1 and result.complete
    assert created == [workspace]
    assert (workspace.cleanups, workspace.starts, workspace.closes) == (1, 1, 1)
    assert workspace.staging == ["a.mp3"]
    assert workspace.reserved == [4] and workspace.released == [4]
    assert len(workspace.discarded) == 1
    assert len(workspace.validated) == 1
    assert workspace.validated[0] == (Path(r"C:\Music"),)


async def test_workspace_is_started_then_closed_when_stopping_before_dispatch(database: Database, tmp_path) -> None:
    plan = _plan()
    pc = make_entry("pc")
    phone = make_entry("phone", kind=DeviceKind.ANDROID)
    assert pc.device is not None and phone.device is not None
    pc_device = _FakeDevice(pc.device, {r"C:\Music\a.mp3": (b"1234", _NOW)})
    phone_device = _FakeDevice(phone.device, {})
    registry, provider = await _prepared(database, plan, pc_device, phone_device)
    workspace = _RecordingWorkspace(tmp_path)
    executor = SyncExecutor(
        registry,
        provider,
        database.unit_of_work,
        workspace_factory=lambda: workspace,
    )

    result = await executor.execute(plan, task_id=TaskId("apply-task"), is_stopping=lambda: True)

    assert result.requires_new_plan and result.pending == 1
    assert phone_device.push_calls == []
    assert (workspace.cleanups, workspace.starts, workspace.closes) == (1, 1, 1)
    assert workspace.staging == [] and workspace.reserved == []
