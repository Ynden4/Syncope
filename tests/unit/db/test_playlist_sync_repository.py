"""SQL ledger tests for sealed playlist sync plans."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import IntegrityError

from factories.paths import make_location
from factories.playlist_plans import CREATED, fact, make_pair, make_plan, make_write
from syncope.application.dto.tasks import TaskId
from syncope.application.playlists.sync.discovery import (
    DiscoveryReport,
    PlaylistCandidate,
    PlaylistPairProposal,
    discovery_pair_id,
)
from syncope.application.playlists.sync.errors import PlaylistPlanInvalidError
from syncope.application.playlists.sync.models import (
    AudioGuard,
    DuplicateOccurrence,
    FrozenPairPlan,
    Issue,
    MissingPlaylistTarget,
    PlaylistSyncObservation,
    PlaylistSyncStepState,
    PlaylistWrite,
    PlaylistWriteKind,
)
from syncope.db.database import Database
from syncope.domain.devices.models import DeviceId, DeviceRoot
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.models import PlaylistId
from syncope.domain.tracks.models import TrackId


def _plan():
    pair = make_pair(
        mode="master",
        leader_device_id=DeviceId("pc"),
        audio_guards=(AudioGuard(fact=fact("pc", r"C:\Music\A.flac"), track_id=TrackId("track-a")),),
        duplicates=(DuplicateOccurrence(0, 2, "same_path", True, DeviceId("pc")),),
        issues=(Issue("duplicate_check_partial", DeviceId("pc"), None, False),),
    )
    write = make_write(pair_id="pair-1", target=pair.left, output="#EXTM3U\nC:\\Music\\A.flac\n")
    return make_plan(pairs=(pair,), writes=(write,))


def _create_plan():
    source = fact("pc", r"C:\Music\Playlists\Mix.m3u8")
    target = make_location("phone", "/storage/emulated/0/Music/Playlists/Mix.m3u8")
    output = "#EXTM3U\n/storage/emulated/0/Music/A.flac\n"
    pair = FrozenPairPlan(
        pair_id="created-1",
        mode="master",
        leader_device_id=DeviceId("pc"),
        left=source,
        right=None,
        left_duplicates="off",
        right_duplicates="off",
    )
    write = PlaylistWrite(
        pair_id="created-1",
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


async def _task(
    database: Database,
    task_id: str,
    *,
    kind: str,
    state: str = "succeeded",
    context: dict[str, object] | None = None,
    summary: dict[str, object] | None = None,
) -> None:
    async with database.engine.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO task_journal (task_id, kind, device_id, state, version, payload_version, "
                "created_at, updated_at, context, summary) VALUES (:task_id, :kind, 'pc', :state, 3, 1, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, :context, :summary)"
            ),
            {
                "task_id": task_id,
                "kind": kind,
                "state": state,
                "context": json.dumps(context or {}),
                "summary": None if summary is None else json.dumps(summary),
            },
        )


async def test_save_get_and_no_hidden_commit(database: Database) -> None:
    plan = _plan()
    await _task(database, "plan-task", kind="playlist_sync_plan")
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.save(TaskId("plan-task"), plan)
    async with database.unit_of_work() as uow:
        assert await uow.playlist_sync.get(plan.plan_id) is None

    async with database.unit_of_work() as uow:
        await uow.playlist_sync.save(TaskId("plan-task"), plan)
        await uow.commit()
    async with database.unit_of_work() as uow:
        stored = await uow.playlist_sync.get(plan.plan_id)
        assert stored is not None
        assert stored.plan == plan
        assert stored.plan_task_id == TaskId("plan-task")
        assert stored.apply_task_id is None
        assert [step.state for step in await uow.playlist_sync.list_steps(plan.plan_id)] == [
            PlaylistSyncStepState.PENDING
        ]
        guards = await uow.playlist_sync.list_audio_guards(plan.plan_id)
        assert len(guards) == 1
        assert guards[0].fact.location.raw_path == r"C:\Music\A.flac"
        assert guards[0].track_id == TrackId("track-a")
        assert len(await uow.playlist_sync.list_duplicates(plan.plan_id)) == 1
        assert len(await uow.playlist_sync.list_issues(plan.plan_id)) == 1


async def test_planning_task_must_have_succeeded(database: Database) -> None:
    plan = _plan()
    await _task(database, "plan-task", kind="playlist_sync_plan", state="failed")
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.save(TaskId("plan-task"), plan)
        await uow.commit()
    async with database.unit_of_work() as uow:
        assert await uow.playlist_sync.get(plan.plan_id) is None


async def test_corrupt_artifact_is_rejected(database: Database) -> None:
    plan = _plan()
    await _task(database, "plan-task", kind="playlist_sync_plan")
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.save(TaskId("plan-task"), plan)
        await uow.commit()
    async with database.engine.begin() as connection:
        await connection.execute(
            text("UPDATE playlist_sync_plans SET artifact = '{}' WHERE plan_id = :plan_id"),
            {"plan_id": plan.plan_id},
        )
    async with database.unit_of_work() as uow:
        with pytest.raises(PlaylistPlanInvalidError):
            await uow.playlist_sync.get(plan.plan_id)


async def test_claim_steps_observations_and_recovery(database: Database) -> None:
    plan = _plan()
    await _task(database, "plan-task", kind="playlist_sync_plan")
    await _task(database, "apply-task", kind="playlist_sync_apply")
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.save(TaskId("plan-task"), plan)
        await uow.commit()

    async with database.unit_of_work() as uow:
        assert await uow.playlist_sync.claim(plan.plan_id, TaskId("apply-task"), 1) is True
        assert await uow.playlist_sync.claim(plan.plan_id, TaskId("apply-task"), 1) is False
        await uow.commit()

    async with database.unit_of_work() as uow:
        stored = await uow.playlist_sync.get_by_apply_task(TaskId("apply-task"))
        assert stored is not None and stored.apply_task_id == TaskId("apply-task")
        await uow.playlist_sync.transition_step(
            plan.plan_id,
            0,
            PlaylistSyncStepState.PENDING,
            PlaylistSyncStepState.RUNNING,
        )
        await uow.playlist_sync.record_observation(plan.plan_id, 0, PlaylistSyncObservation.PUBLISHED)
        await uow.commit()

    async with database.unit_of_work() as uow:
        await uow.playlist_sync.recover_apply(TaskId("apply-task"), "playlist_executor_lost")
        await uow.commit()
    async with database.unit_of_work() as uow:
        steps = await uow.playlist_sync.list_steps(plan.plan_id)
        assert steps[0].state is PlaylistSyncStepState.UNCERTAIN
        assert steps[0].code == "playlist_executor_lost"
        assert steps[0].observation is PlaylistSyncObservation.PUBLISHED


async def test_backup_is_persisted_only_with_running_and_validated(database: Database) -> None:
    plan = _plan()
    await _task(database, "plan-task", kind="playlist_sync_plan")
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.save(TaskId("plan-task"), plan)
        await uow.commit()
    original = b"#EXTM3U\nold\n"
    digest = hashlib.sha256(original).hexdigest()
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.start(plan.plan_id, 0, original, digest)
        assert await uow.playlist_sync.get_backup(plan.plan_id, 0) == original
        await uow.commit()
    async with database.unit_of_work() as uow:
        steps = await uow.playlist_sync.list_steps(plan.plan_id)
        assert steps[0].state is PlaylistSyncStepState.RUNNING
        assert steps[0].backup_sha256 == digest
        await uow.playlist_sync.finish(plan.plan_id, 0, PlaylistSyncStepState.DONE, None)
        await uow.commit()
    async with database.unit_of_work() as uow:
        steps = await uow.playlist_sync.list_steps(plan.plan_id)
        assert steps[0].state is PlaylistSyncStepState.DONE


async def test_empty_original_playlist_is_a_valid_backup(database: Database) -> None:
    plan = _plan()
    await _task(database, "plan-task", kind="playlist_sync_plan")
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.save(TaskId("plan-task"), plan)
        await uow.commit()
    original = b""
    digest = hashlib.sha256(original).hexdigest()
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.start(plan.plan_id, 0, original, digest)
        assert await uow.playlist_sync.get_backup(plan.plan_id, 0) == original
        await uow.commit()
    async with database.unit_of_work() as uow:
        steps = await uow.playlist_sync.list_steps(plan.plan_id)
        assert steps[0].backup_sha256 == digest


async def test_backup_digest_corruption_is_rejected(database: Database) -> None:
    plan = _plan()
    await _task(database, "plan-task", kind="playlist_sync_plan")
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.save(TaskId("plan-task"), plan)
        await uow.commit()
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.start(plan.plan_id, 0, b"old", hashlib.sha256(b"old").hexdigest())
        await uow.commit()
    async with database.engine.begin() as connection:
        await connection.execute(
            text("UPDATE playlist_sync_steps SET backup = :backup WHERE plan_id = :plan_id AND action_index = 0"),
            {"backup": b"tampered", "plan_id": plan.plan_id},
        )
    async with database.unit_of_work() as uow:
        with pytest.raises(PlaylistPlanInvalidError):
            await uow.playlist_sync.get_backup(plan.plan_id, 0)


async def test_clear_removes_all_rows(database: Database) -> None:
    plan = _plan()
    await _task(database, "plan-task", kind="playlist_sync_plan")
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.save(TaskId("plan-task"), plan)
        await uow.commit()
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.clear(plan.plan_id)
        await uow.commit()
    async with database.unit_of_work() as uow:
        assert await uow.playlist_sync.get(plan.plan_id) is None
        assert await uow.playlist_sync.list_steps(plan.plan_id) == ()
        assert await uow.playlist_sync.list_audio_guards(plan.plan_id) == ()
        assert await uow.playlist_sync.list_duplicates(plan.plan_id) == ()
        assert await uow.playlist_sync.list_issues(plan.plan_id) == ()


async def test_guard_physical_key_is_unique_per_plan(database: Database) -> None:
    plan = _plan()
    await _task(database, "plan-task", kind="playlist_sync_plan")
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.save(TaskId("plan-task"), plan)
        await uow.commit()
    async with database.engine.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO playlist_sync_audio_guards "
                "(plan_id, action_index, device_id, path, physical_key, size, modified_at, sha256, track_id) "
                "VALUES (:plan_id, 5, 'pc', 'C:\\Music\\B.flac', 'c:/music/b.flac', 1, :now, NULL, 't')"
            ),
            {"plan_id": plan.plan_id, "now": CREATED},
        )
        with pytest.raises(IntegrityError):
            await connection.execute(
                text(
                    "INSERT INTO playlist_sync_audio_guards "
                    "(plan_id, action_index, device_id, path, physical_key, size, modified_at, sha256, track_id) "
                    "VALUES (:plan_id, 6, 'pc', 'C:\\Music\\B.flac', 'c:/music/b.flac', 1, :now, NULL, 't')"
                ),
                {"plan_id": plan.plan_id, "now": CREATED},
            )


async def test_discovery_report_persists_canonical_rows_and_round_trips(database: Database) -> None:
    left = PlaylistCandidate(
        device_id=DeviceId("pc"),
        location=DeviceLocation(DeviceId("pc"), r"C:\Music\Playlists\Mix.m3u8"),
        name="Mix",
        playlist_id=PlaylistId("left-id"),
        identities=frozenset({hashlib.sha256(b"a").hexdigest()}),
        complete=True,
    )
    right = PlaylistCandidate(
        device_id=DeviceId("phone"),
        location=DeviceLocation(DeviceId("phone"), "/storage/emulated/0/Music/Playlists/Mix.m3u8"),
        name="Mix",
        playlist_id=PlaylistId("right-id"),
        identities=frozenset({hashlib.sha256(b"a").hexdigest()}),
        complete=True,
    )
    proposal = PlaylistPairProposal(
        pair_id=discovery_pair_id(left, right),
        left=left,
        right=right,
        score_bps=10_000,
        matched_by="content",
        status="eligible",
    )
    report = DiscoveryReport(proposals=(proposal,), saved_count=1, complete=True)
    await _task(
        database,
        "discover-task",
        kind="playlist_discover",
        context={"save": True},
        summary={"complete": True},
    )
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.save_discovery_report(TaskId("discover-task"), report)
        await uow.commit()
    async with database.unit_of_work() as uow:
        stored = await uow.playlist_sync.get_discovery_report(TaskId("discover-task"))
    assert stored == report
    async with database.unit_of_work() as uow:
        assert await uow.playlist_sync.get_discovery_report(TaskId("missing-task")) is None


async def test_discovery_report_is_absent_for_non_discovery_or_unsuccessful_tasks(database: Database) -> None:
    await _task(database, "plan-task", kind="playlist_sync_plan")
    await _task(database, "failed-discover", kind="playlist_discover", state="failed")
    async with database.unit_of_work() as uow:
        assert await uow.playlist_sync.get_discovery_report(TaskId("plan-task")) is None
        assert await uow.playlist_sync.get_discovery_report(TaskId("failed-discover")) is None


async def test_durable_restart_reads_the_same_plan(tmp_path: Path) -> None:
    database_path = tmp_path / "restart.sqlite3"
    url = URL.create("sqlite+aiosqlite", database=str(database_path))
    first = Database(url)
    try:
        from syncope.db.models import Base

        async with first.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await _task(first, "plan-task", kind="playlist_sync_plan")
        plan = _plan()
        async with first.unit_of_work() as uow:
            await uow.playlist_sync.save(TaskId("plan-task"), plan)
            await uow.commit()
    finally:
        await first.close()

    second = Database(url)
    try:
        async with second.unit_of_work() as uow:
            stored = await uow.playlist_sync.get(plan.plan_id)
            assert stored is not None and stored.plan == plan
    finally:
        await second.close()


async def test_create_start_has_no_backup(database: Database) -> None:
    plan = _create_plan()
    await _task(database, "plan-task", kind="playlist_sync_plan")
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.save(TaskId("plan-task"), plan)
        await uow.commit()
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.start(plan.plan_id, 0, None, None)
        assert await uow.playlist_sync.get_backup(plan.plan_id, 0) is None
        await uow.commit()
    async with database.unit_of_work() as uow:
        steps = await uow.playlist_sync.list_steps(plan.plan_id)
        assert steps[0].state is PlaylistSyncStepState.RUNNING
        assert steps[0].backup_sha256 is None
        await uow.playlist_sync.finish(plan.plan_id, 0, PlaylistSyncStepState.DONE, None)
        await uow.commit()
    async with database.unit_of_work() as uow:
        assert (await uow.playlist_sync.list_steps(plan.plan_id))[0].state is PlaylistSyncStepState.DONE


async def test_replace_start_rejects_null_backup(database: Database) -> None:
    plan = _plan()
    await _task(database, "plan-task", kind="playlist_sync_plan")
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.save(TaskId("plan-task"), plan)
        await uow.commit()
    async with database.unit_of_work() as uow:
        with pytest.raises(PlaylistPlanInvalidError):
            await uow.playlist_sync.start(plan.plan_id, 0, None, None)


async def test_running_create_is_recovered_as_uncertain(database: Database) -> None:
    plan = _create_plan()
    await _task(database, "plan-task", kind="playlist_sync_plan")
    await _task(database, "apply-task", kind="playlist_sync_apply")
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.save(TaskId("plan-task"), plan)
        await uow.commit()
    async with database.unit_of_work() as uow:
        assert await uow.playlist_sync.claim(plan.plan_id, TaskId("apply-task"), 1) is True
        await uow.playlist_sync.start(plan.plan_id, 0, None, None)
        await uow.commit()
    async with database.unit_of_work() as uow:
        await uow.playlist_sync.recover_apply(TaskId("apply-task"), "playlist_executor_lost")
        await uow.commit()
    async with database.unit_of_work() as uow:
        steps = await uow.playlist_sync.list_steps(plan.plan_id)
        assert steps[0].state is PlaylistSyncStepState.UNCERTAIN
        assert steps[0].code == "playlist_executor_lost"
        assert steps[0].backup_sha256 is None
