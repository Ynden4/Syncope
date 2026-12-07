"""Executor tests: claim, backup barrier, readback and inspect."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

import factories.playlist_sync as harness
from factories.paths import make_location
from factories.playlist_plans import CREATED, make_pair, make_plan, make_write
from syncope.application.dto.tasks import TaskId
from syncope.application.playlists.sync.errors import (
    PlaylistPlanInvalidError,
    PlaylistPlanLimitError,
    PlaylistPlanStaleError,
)
from syncope.application.playlists.sync.executor import PlaylistSyncExecutor
from syncope.application.playlists.sync.models import (
    MissingPlaylistTarget,
    PlaylistSyncObservation,
    PlaylistSyncStepState,
    PlaylistWrite,
    PlaylistWriteKind,
    StoredPlaylistSyncPlan,
)
from syncope.application.playlists.sync.reads import PlaylistSyncReads
from syncope.application.playlists.sync.writer import ApplyStepOutcome
from syncope.domain.devices.models import DeviceId, DeviceRoot
from syncope.domain.sync.models import FileEvidence
from syncope.infra.fs.backup_export import LocalPlaylistBackupExporter


class FakeRepo:
    def __init__(self, plan) -> None:
        self.plan = plan
        self.claimed = 0
        self.started: list[tuple[int, bytes | None, str | None]] = []
        self.finished: list[tuple[int, PlaylistSyncStepState, str | None]] = []
        self.observed: list[tuple[int, PlaylistSyncObservation]] = []
        self.backups: dict[int, bytes] = {}

    async def get(self, plan_id: str):
        return StoredPlaylistSyncPlan(TaskId("plan-task"), None, self.plan) if plan_id == self.plan.plan_id else None

    async def claim(self, plan_id: str, apply_task_id: TaskId, action_count: int) -> bool:
        self.claimed += 1
        return self.claimed == 1

    async def start(self, plan_id: str, index: int, original: bytes | None, digest: str | None) -> None:
        self.started.append((index, original, digest))
        if original is not None:
            self.backups[index] = original

    async def finish(self, plan_id: str, index: int, state: PlaylistSyncStepState, code: str | None) -> None:
        self.finished.append((index, state, code))

    async def record_observation(self, plan_id: str, index: int, observation: PlaylistSyncObservation) -> None:
        self.observed.append((index, observation))

    async def get_backup(self, plan_id: str, index: int) -> bytes | None:
        return self.backups.get(index)


class FakeUoW:
    def __init__(self, repo: FakeRepo) -> None:
        self.playlist_sync = repo
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1


class FakeWriter:
    def __init__(self) -> None:
        self.calls = 0

    async def apply(self, plan, devices, *, is_stopping=lambda: False, on_start=None, on_finish=None, hashing=None):
        self.calls += 1
        outcomes = []
        for index, write in enumerate(plan.writes):
            original = None if write.kind is PlaylistWriteKind.CREATE else b"audio"
            if on_start is not None:
                await on_start(index, write, original)
            outcome = ApplyStepOutcome(index, PlaylistSyncStepState.DONE, None, PlaylistSyncObservation.PUBLISHED)
            if on_finish is not None:
                await on_finish(index, outcome)
            outcomes.append(outcome)
        return tuple(outcomes)


def plan_with_write():
    pair = make_pair(mode="master", leader_device_id=DeviceId("pc"))
    write = make_write(pair_id="pair-1", target=pair.left, output="#EXTM3U\nC:\\Music\\A.flac\n")
    return make_plan(pairs=(pair,), writes=(write,))


def create_plan():
    pair = replace(make_pair(mode="master", leader_device_id=DeviceId("pc")), right=None)
    target = make_location("phone", "/storage/emulated/0/Music/Playlists/Mix.m3u8")
    output = "#EXTM3U\n/storage/emulated/0/Music/A.flac\n"
    write = PlaylistWrite(
        pair_id="pair-1",
        target=MissingPlaylistTarget(
            location=target,
            root=DeviceRoot(raw="/storage/emulated/0/Music", slot="music"),
        ),
        output_utf8=output,
        output_sha256=hashlib.sha256(output.encode("utf-8")).hexdigest(),
        entries_before=0,
        entries_after=1,
        merge_removed=0,
        duplicates_removed=0,
        kind=PlaylistWriteKind.CREATE,
    )
    return make_plan(pairs=(pair,), writes=(write,))


class FakeReads:
    async def observe_file(self, device, transport, location):
        return FileEvidence(location=location, size=10, modified_at=CREATED, sha256=None)


def devices():
    entry = harness.make_entry("pc")
    return {DeviceId("pc"): (entry, harness.FakeTransport(entry.device, {}))}


def test_apply_claims_once_and_persists_backup_and_terminal_state() -> None:
    plan = plan_with_write()
    repo = FakeRepo(plan)
    writer = FakeWriter()
    executor = PlaylistSyncExecutor(
        lambda: FakeUoW(repo),
        cast(PlaylistSyncReads, None),
        writer,
        backup_exporter=LocalPlaylistBackupExporter(),
    )
    report = asyncio.run(executor.apply(plan.plan_id, TaskId("apply-task"), devices()))
    assert report.complete is True
    assert writer.calls == 1
    assert repo.claimed == 1
    assert repo.started == [(0, b"audio", hashlib.sha256(b"audio").hexdigest())]
    assert repo.finished == [(0, PlaylistSyncStepState.DONE, None)]
    assert repo.observed == [(0, PlaylistSyncObservation.PUBLISHED)]


def test_apply_rejects_backup_budget_before_claim() -> None:
    big = FileEvidence(
        location=make_location("pc", r"C:\Music\Lists\Mix.m3u8"),
        size=4 * 1024 * 1024 + 1,
        modified_at=CREATED,
        sha256="a" * 64,
    )
    write = make_write(pair_id="pair-1", target=big, output="#EXTM3U\n")
    plan = make_plan(pairs=(make_pair(mode="master", leader_device_id=DeviceId("pc"), left=big),), writes=(write,))
    repo = FakeRepo(plan)
    executor = PlaylistSyncExecutor(
        lambda: FakeUoW(repo),
        cast(PlaylistSyncReads, None),
        FakeWriter(),
        backup_exporter=LocalPlaylistBackupExporter(),
    )
    with pytest.raises(PlaylistPlanLimitError):
        asyncio.run(executor.apply(plan.plan_id, TaskId("apply-task"), devices()))
    assert repo.claimed == 0


def test_inspect_observes_without_publishing_and_exports_exclusive_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = plan_with_write()
    repo = FakeRepo(plan)
    repo.backups[0] = b"audio"
    executor = PlaylistSyncExecutor(
        lambda: FakeUoW(repo),
        cast(PlaylistSyncReads, FakeReads()),
        FakeWriter(),
        backup_exporter=LocalPlaylistBackupExporter(),
    )

    async def fake_hash(transport, device, location, *, size, modified_at, budget):
        return plan.writes[0].output_sha256

    async def fake_observe(device, transport, location):
        return FileEvidence(location=location, size=10, modified_at=CREATED, sha256=None)

    monkeypatch.setattr("syncope.application.playlists.sync.executor.full_sha256", fake_hash)
    monkeypatch.setattr(executor._reads, "observe_file", fake_observe, raising=False)
    report = asyncio.run(executor.inspect(plan.plan_id, devices(), backup_dir=tmp_path))
    assert report.observations[0].observation is PlaylistSyncObservation.PUBLISHED
    assert report.observations[0].backup_available is True
    assert (tmp_path / f"{plan.plan_id}-0.m3u8").read_bytes() == b"audio"
    with pytest.raises(PlaylistPlanInvalidError):
        asyncio.run(executor.inspect(plan.plan_id, devices(), backup_dir=tmp_path))


def test_apply_create_starts_without_backup() -> None:
    plan = create_plan()
    repo = FakeRepo(plan)
    executor = PlaylistSyncExecutor(
        lambda: FakeUoW(repo),
        cast(PlaylistSyncReads, FakeReads()),
        FakeWriter(),
        backup_exporter=LocalPlaylistBackupExporter(),
    )

    report = asyncio.run(executor.apply(plan.plan_id, TaskId("apply-task"), devices()))

    assert report.complete is True
    assert repo.started == [(0, None, None)]
    assert repo.backups == {}
    assert repo.finished == [(0, PlaylistSyncStepState.DONE, None)]


def test_inspect_create_reports_link_not_required_and_no_backup() -> None:
    plan = create_plan()
    repo = FakeRepo(plan)
    executor = PlaylistSyncExecutor(
        lambda: FakeUoW(repo),
        cast(PlaylistSyncReads, FakeReads()),
        FakeWriter(),
        backup_exporter=LocalPlaylistBackupExporter(),
    )

    report = asyncio.run(executor.inspect(plan.plan_id, devices()))

    assert report.observations[0].backup_available is False
    assert report.observations[0].link_state == "not_required"


def test_apply_rejects_schema_v1_plan() -> None:
    plan = replace(plan_with_write(), schema_version=1, algorithm_version=1)
    repo = FakeRepo(plan)
    executor = PlaylistSyncExecutor(
        lambda: FakeUoW(repo),
        cast(PlaylistSyncReads, FakeReads()),
        FakeWriter(),
        backup_exporter=LocalPlaylistBackupExporter(),
    )

    with pytest.raises(PlaylistPlanStaleError):
        asyncio.run(executor.apply(plan.plan_id, TaskId("apply-task"), devices()))
