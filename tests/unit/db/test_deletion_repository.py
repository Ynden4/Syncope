"""Physical track deletion and playlist compaction."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from factories.paths import make_location
from factories.playlists import make_playlist
from factories.tracks import make_track
from syncope.application.deletion.errors import DeletionPlanStorageError, DeletionStepTransitionError
from syncope.application.deletion.models import DeletionArtifact, DeletionStepState, DeletionTarget
from syncope.db.database import Database
from syncope.db.repositories.deletion import SqlDeletionRepository
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.playlists.models import PlaylistId
from syncope.domain.tracks.models import TrackId, TrackList


async def _add(database: Database, tracks: list[object], playlists: list[object]) -> None:
    async with database.unit_of_work() as unit:
        await unit.tracks.add_tracks(tracks)  # type: ignore[arg-type]
        await unit.playlists.add_playlists(playlists)  # type: ignore[arg-type]
        await unit.commit()


async def _positions(database: Database, playlist_id: str) -> list[tuple[int, str]]:
    async with database.engine.connect() as connection:
        rows = await connection.execute(
            text(
                "SELECT e.position, e.track_id FROM playlist_entries e "
                "JOIN playlists p ON p.id = e.playlist_id "
                "WHERE p.playlist_id = :playlist_id ORDER BY e.position"
            ),
            {"playlist_id": playlist_id},
        )
        return [(int(position), str(track_id)) for position, track_id in rows]


async def _hard_delete(database: Database, *track_ids: str) -> int:
    factory = async_sessionmaker(database.engine, expire_on_commit=False)
    async with factory() as session:
        repository = SqlDeletionRepository(session)
        deleted = await repository.hard_delete_tracks(tuple(TrackId(value) for value in track_ids))
        await session.commit()
        return deleted


async def test_delete_compacts_positions_and_preserves_repeats(database: Database) -> None:
    first = make_track(track_id=TrackId("first"))
    second = make_track(track_id=TrackId("second"))
    third = make_track(track_id=TrackId("third"))
    playlist = make_playlist(
        tracks=TrackList([first, second, first, third]),
        playlist_id=PlaylistId("mix"),
    )
    await _add(database, [first, second, third], [playlist])

    assert await _hard_delete(database, "second") == 1

    assert await _positions(database, "mix") == [(0, "first"), (1, "first"), (2, "third")]


async def test_delete_multiple_tracks_and_empty_playlist(database: Database) -> None:
    first = make_track(track_id=TrackId("first"))
    second = make_track(track_id=TrackId("second"))
    mix = make_playlist(
        tracks=TrackList([first, second]),
        playlist_id=PlaylistId("mix"),
    )
    empty = make_playlist(
        tracks=TrackList([]),
        location=make_location("pc", r"C:\Music\Mix\empty.m3u8"),
        playlist_id=PlaylistId("empty"),
    )
    await _add(database, [first, second], [mix, empty])

    assert await _hard_delete(database, "first", "second") == 2

    assert await _positions(database, "mix") == []
    assert await _positions(database, "empty") == []


async def test_repeat_delete_is_zero_and_location_is_freed(database: Database) -> None:
    first = make_track(track_id=TrackId("first"), locations=frozenset({make_location()}))
    await _add(database, [first], [])

    assert await _hard_delete(database, "first") == 1
    assert await _hard_delete(database, "first") == 0

    replacement = make_track(track_id=TrackId("replacement"), locations=frozenset({make_location()}))
    await _add(database, [replacement], [])
    async with database.engine.connect() as connection:
        rows = await connection.execute(text("SELECT track_id FROM tracks WHERE track_id = 'replacement'"))
        assert rows.scalar_one() == "replacement"


async def test_locations_are_removed_by_cascade(database: Database) -> None:
    first = make_track(track_id=TrackId("first"), locations=frozenset({make_location()}))
    await _add(database, [first], [])

    await _hard_delete(database, "first")

    async with database.engine.connect() as connection:
        rows = await connection.execute(text("SELECT COUNT(*) FROM track_locations WHERE track_id = 'first'"))
        assert rows.scalar_one() == 0


async def test_rollback_restores_track_and_positions(database: Database) -> None:
    first = make_track(track_id=TrackId("first"))
    second = make_track(track_id=TrackId("second"))
    playlist = make_playlist(
        tracks=TrackList([first, second]),
        playlist_id=PlaylistId("mix"),
    )
    await _add(database, [first, second], [playlist])

    factory = async_sessionmaker(database.engine, expire_on_commit=False)
    async with factory() as session:
        repository = SqlDeletionRepository(session)
        assert await repository.hard_delete_tracks((TrackId("first"),)) == 1
        await session.rollback()

    assert await _positions(database, "mix") == [(0, "first"), (1, "second")]
    async with database.engine.connect() as connection:
        rows = await connection.execute(text("SELECT COUNT(*) FROM tracks"))
        assert rows.scalar_one() == 2


def _journal_artifact() -> DeletionArtifact:
    location = make_location("pc", r"C:\Music\Artist\song.mp3")
    return DeletionArtifact(
        plan_id="f" * 32,
        mode="omni_track",
        selected_id="seed",
        device_fingerprint="a" * 64,
        matching_fingerprint=None,
        deletion_fingerprint="b" * 64,
        matches=(),
        owners=((TrackId("seed"), (location,)),),
        unlinks=(DeletionTarget(location=location, expected=FilePrecondition(10, datetime(2026, 1, 1, tzinfo=UTC))),),
        playlists=(),
        warnings=(),
    )


async def test_journal_save_load_and_no_hidden_commit(database: Database) -> None:
    artifact = _journal_artifact()
    async with database.unit_of_work() as uow:
        await uow.deletion.save(artifact)
    async with database.unit_of_work() as uow:
        assert await uow.deletion.load(artifact.plan_id) is None

    async with database.unit_of_work() as uow:
        await uow.deletion.save(artifact)
        await uow.commit()
    async with database.unit_of_work() as uow:
        assert await uow.deletion.load(artifact.plan_id) == artifact
        records = await uow.deletion.list_steps(artifact.plan_id)
    assert [record.step_index for record in records] == [0, 1]
    assert all(record.state is DeletionStepState.PENDING for record in records)


async def test_journal_rejects_corrupt_digest_and_index(database: Database) -> None:
    artifact = _journal_artifact()
    async with database.unit_of_work() as uow:
        await uow.deletion.save(artifact)
        await uow.commit()
    async with database.engine.begin() as connection:
        await connection.execute(text("UPDATE deletion_plans SET digest = '0' || substr(digest, 2)"))
    async with database.unit_of_work() as uow:
        with pytest.raises(DeletionPlanStorageError):
            await uow.deletion.load(artifact.plan_id)
    async with database.engine.begin() as connection:
        await connection.execute(text("DELETE FROM deletion_plans"))
    async with database.unit_of_work() as uow:
        await uow.deletion.save(artifact)
        await uow.commit()
    async with database.engine.begin() as connection:
        await connection.execute(
            text("DELETE FROM deletion_steps WHERE step_index = 1 AND plan_id = :plan_id"),
            {"plan_id": artifact.plan_id},
        )
    async with database.unit_of_work() as uow:
        with pytest.raises(DeletionPlanStorageError):
            await uow.deletion.load(artifact.plan_id)


async def test_journal_start_and_transitions(database: Database) -> None:
    artifact = _journal_artifact()
    async with database.unit_of_work() as uow:
        await uow.deletion.save(artifact)
        await uow.commit()
    async with database.unit_of_work() as uow:
        assert await uow.deletion.start(artifact.plan_id) is True
        assert await uow.deletion.start(artifact.plan_id) is False
        await uow.deletion.transition(artifact.plan_id, 0, DeletionStepState.PENDING, DeletionStepState.RUNNING)
        await uow.deletion.transition(artifact.plan_id, 0, DeletionStepState.RUNNING, DeletionStepState.DONE)
        await uow.commit()
    async with database.unit_of_work() as uow:
        with pytest.raises(DeletionStepTransitionError):
            await uow.deletion.transition(artifact.plan_id, 0, DeletionStepState.DONE, DeletionStepState.RUNNING)
        with pytest.raises(DeletionStepTransitionError):
            await uow.deletion.transition(artifact.plan_id, 1, DeletionStepState.RUNNING, DeletionStepState.DONE)
        await uow.deletion.recover(artifact.plan_id)
        await uow.commit()
    async with database.unit_of_work() as uow:
        records = await uow.deletion.list_steps(artifact.plan_id)
    assert [record.state for record in records] == [DeletionStepState.DONE, DeletionStepState.PENDING]


async def test_journal_recover_running_step(database: Database) -> None:
    artifact = _journal_artifact()
    async with database.unit_of_work() as uow:
        await uow.deletion.save(artifact)
        await uow.deletion.transition(artifact.plan_id, 0, DeletionStepState.PENDING, DeletionStepState.RUNNING)
        await uow.commit()
    async with database.unit_of_work() as uow:
        assert await uow.deletion.recover(artifact.plan_id) == 1
        await uow.commit()
    async with database.unit_of_work() as uow:
        records = await uow.deletion.list_steps(artifact.plan_id)
    assert records[0].state is DeletionStepState.UNCERTAIN
    assert records[0].code == "executor_lost"


async def test_journal_duplicate_plan_is_rejected(database: Database) -> None:
    artifact = _journal_artifact()
    async with database.unit_of_work() as uow:
        await uow.deletion.save(artifact)
        with pytest.raises(DeletionPlanStorageError):
            await uow.deletion.save(artifact)
