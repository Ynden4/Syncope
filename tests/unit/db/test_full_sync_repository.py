"""Durable full-sync run ledger: creation, subplan claims and recovery."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from factories.full_sync_plans import make_catalog_plan, make_copy_action, make_full_sync_plan
from syncope.application.dto.tasks import TaskId
from syncope.application.full_sync.models import FullSyncActionKind, FullSyncActionState, FullSyncPhase
from syncope.db.database import Database
from syncope.db.errors import DatabaseMappingError


async def _task(database: Database, task_id: str, kind: str = "full_sync") -> None:
    async with database.engine.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO task_journal (task_id, kind, device_id, state, version, payload_version, "
                "created_at, updated_at, context) VALUES (:task_id, :kind, 'pc', 'pending', 1, 1, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, '{}')"
            ),
            {"task_id": task_id, "kind": kind},
        )


async def _seed(database: Database, plan) -> None:
    task_id = TaskId(plan.plan_id)
    await _task(database, task_id.value)
    async with database.unit_of_work() as uow:
        await uow.sync.save(task_id, plan.catalog_plan)
        await uow.playlist_sync.save(task_id, plan.playlist_plan)
        assert await uow.sync.claim_for_full_sync(
            plan.catalog_plan.plan_id,
            task_id,
            plan.catalog_plan.ledger_action_count,
        )
        assert await uow.playlist_sync.claim_for_full_sync(
            plan.playlist_plan.plan_id,
            task_id,
            len(plan.playlist_plan.writes),
        )
        await uow.full_sync.create(task_id, plan)
        await uow.commit()


async def test_create_and_read_full_sync_run(database: Database) -> None:
    plan = make_full_sync_plan(
        catalog_plan=make_catalog_plan(make_copy_action(), plan_id="a" * 32),
        plan_id="a" * 32,
    )
    await _seed(database, plan)
    async with database.unit_of_work() as uow:
        stored = await uow.full_sync.get(TaskId(plan.plan_id))
        by_plan = await uow.full_sync.get_by_plan(plan.plan_id)
    assert stored is not None and by_plan is not None
    assert stored.plan == plan
    assert stored.state == "planned"
    assert stored.current_phase is FullSyncPhase.CATALOG_COPY
    assert [action.kind for action in stored.actions] == [
        FullSyncActionKind.CATALOG_COPY,
        FullSyncActionKind.CATALOG_INGEST,
        FullSyncActionKind.DATABASE_COMMIT,
    ]


async def test_playlist_delete_actions_are_journaled_in_phase_order(database: Database) -> None:
    from dataclasses import replace

    from factories.full_sync_plans import DIGEST, NOW, make_deletion_plan
    from factories.paths import make_location
    from syncope.application.deletion.models import DeletionTarget
    from syncope.application.full_sync.models import PlaylistDeletion
    from syncope.domain.devices.scan import FilePrecondition

    deletion = replace(
        make_deletion_plan(),
        playlist_deletes=(
            PlaylistDeletion(
                pair_id="pair-1",
                manual=True,
                target=DeletionTarget(
                    location=make_location("phone", "/storage/emulated/0/Music/Playlists/Mix.m3u8"),
                    expected=FilePrecondition(size=10, modified_at=NOW),
                    sha256=DIGEST,
                ),
                expected_pair_digest="a" * 64,
            ),
        ),
    )
    plan = make_full_sync_plan(deletion_plan=deletion, plan_id="c" * 32)
    await _seed(database, plan)
    async with database.unit_of_work() as uow:
        stored = await uow.full_sync.get(TaskId(plan.plan_id))
    assert stored is not None
    kinds = [action.kind for action in stored.actions]
    assert FullSyncActionKind.PLAYLIST_DELETE in kinds
    assert kinds.index(FullSyncActionKind.PLAYLIST_DELETE) < kinds.index(FullSyncActionKind.DATABASE_COMMIT)
    action = next(action for action in stored.actions if action.kind is FullSyncActionKind.PLAYLIST_DELETE)
    assert action.path == "/storage/emulated/0/Music/Playlists/Mix.m3u8"


async def test_mark_recover_and_shape_validation(database: Database) -> None:
    plan = make_full_sync_plan(plan_id="b" * 32)
    task_id = TaskId(plan.plan_id)
    await _seed(database, plan)
    async with database.unit_of_work() as uow:
        await uow.full_sync.set_phase(task_id, FullSyncPhase.CATALOG_COPY)
        await uow.full_sync.mark_action(task_id, 0, FullSyncActionState.RUNNING)
        await uow.commit()
    async with database.unit_of_work() as uow:
        stored = await uow.full_sync.get(task_id)
        assert stored is not None and stored.state == "running"
        await uow.full_sync.recover(task_id, "full_sync_executor_lost")
        await uow.commit()
    async with database.unit_of_work() as uow:
        recovered = await uow.full_sync.get(task_id)
    assert recovered is not None
    assert recovered.state == "interrupted"
    assert recovered.actions[0].state is FullSyncActionState.UNCERTAIN
    assert recovered.actions[0].code == "full_sync_executor_lost"

    async with database.engine.begin() as connection:
        await connection.execute(
            text("DELETE FROM full_sync_actions WHERE task_id = :task_id AND action_index = 0"),
            {"task_id": task_id.value},
        )
    async with database.unit_of_work() as uow:
        with pytest.raises(DatabaseMappingError):
            await uow.full_sync.get(task_id)
