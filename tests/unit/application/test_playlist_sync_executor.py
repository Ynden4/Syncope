"""Executor tests: claim, backup barrier, readback and inspect."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import cast

import pytest

import unit.application.playlist_sync_harness as harness
from factories.paths import make_location
from syncope.application.dto.tasks import TaskId
from syncope.application.playlists.sync_executor import PlaylistSyncExecutor
from syncope.application.playlists.sync_models import (
    PlaylistPlanInvalidError,
    PlaylistPlanLimitError,
    PlaylistSyncObservation,
    PlaylistSyncStepState,
    StoredPlaylistSyncPlan,
)
from syncope.application.playlists.sync_reads import PlaylistSyncReads
from syncope.application.playlists.sync_writer import ApplyStepOutcome
from syncope.domain.devices.models import DeviceId
from syncope.domain.sync.models import FileEvidence
from unit.application.test_playlist_merge import CREATED, make_pair, make_plan, make_write


class FakeRepo:
    def __init__(self, plan) -> None:
        self.plan = plan
        self.claimed = 0
        self.started: list[tuple[int, bytes, str]] = []
        self.finished: list[tuple[int, PlaylistSyncStepState, str | None]] = []
        self.observed: list[tuple[int, PlaylistSyncObservation]] = []
        self.backups: dict[int, bytes] = {}

    async def get(self, plan_id: str):
        return StoredPlaylistSyncPlan(TaskId("plan-task"), None, self.plan) if plan_id == self.plan.plan_id else None

    async def claim(self, plan_id: str, apply_task_id: TaskId, action_count: int) -> bool:
        self.claimed += 1
        return self.claimed == 1

    async def start(self, plan_id: str, index: int, original: bytes, digest: str) -> None:
        self.started.append((index, original, digest))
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
            original = b"audio"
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
    executor = PlaylistSyncExecutor(lambda: FakeUoW(repo), cast(PlaylistSyncReads, None), writer)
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
    executor = PlaylistSyncExecutor(lambda: FakeUoW(repo), cast(PlaylistSyncReads, None), FakeWriter())
    with pytest.raises(PlaylistPlanLimitError):
        asyncio.run(executor.apply(plan.plan_id, TaskId("apply-task"), devices()))
    assert repo.claimed == 0


def test_inspect_observes_without_publishing_and_exports_exclusive_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = plan_with_write()
    repo = FakeRepo(plan)
    repo.backups[0] = b"audio"
    executor = PlaylistSyncExecutor(lambda: FakeUoW(repo), cast(PlaylistSyncReads, FakeReads()), FakeWriter())

    async def fake_hash(transport, device, location, *, size, modified_at, budget):
        return plan.writes[0].output_sha256

    async def fake_observe(device, transport, location):
        return FileEvidence(location=location, size=10, modified_at=CREATED, sha256=None)

    monkeypatch.setattr("syncope.application.playlists.sync_executor.full_sha256", fake_hash)
    monkeypatch.setattr(executor._reads, "observe_file", fake_observe, raising=False)
    report = asyncio.run(executor.inspect(plan.plan_id, devices(), backup_dir=tmp_path))
    assert report.observations[0].observation is PlaylistSyncObservation.PUBLISHED
    assert report.observations[0].backup_available is True
    assert (tmp_path / f"{plan.plan_id}-0.m3u8").read_bytes() == b"audio"
    with pytest.raises(PlaylistPlanInvalidError):
        asyncio.run(executor.inspect(plan.plan_id, devices(), backup_dir=tmp_path))
