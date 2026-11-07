"""Unit tests for the UnitOfWork transaction boundary."""

import asyncio

import pytest
from sqlalchemy.exc import SQLAlchemyError

from factories.playlists import make_playlist
from factories.tracks import make_track
from syncope.db.database import Database
from syncope.db.errors import DatabaseTransactionError, UnitOfWorkStateError
from syncope.domain.playlists.filters import PlaylistQuery
from syncope.domain.tracks.filters import TrackQuery
from syncope.domain.tracks.models import TrackList


async def _tracks(database: Database) -> list[object]:
    async with database.unit_of_work() as unit:
        return list((await unit.tracks.find(TrackQuery())).tracks)


async def test_commit_persists_changes(database: Database) -> None:
    track = make_track()

    async with database.unit_of_work() as unit:
        await unit.tracks.add_tracks([track])
        await unit.commit()

    assert [item.track_id for item in await _tracks(database)] == [track.track_id]


async def test_exit_without_commit_rolls_back(database: Database) -> None:
    async with database.unit_of_work() as unit:
        await unit.tracks.add_tracks([make_track()])

    assert await _tracks(database) == []


async def test_exception_rolls_back(database: Database) -> None:
    with pytest.raises(ValueError):
        async with database.unit_of_work() as unit:
            await unit.tracks.add_tracks([make_track()])
            raise ValueError("boom")

    assert await _tracks(database) == []


async def test_cancellation_rolls_back(database: Database) -> None:
    with pytest.raises(asyncio.CancelledError):
        async with database.unit_of_work() as unit:
            await unit.tracks.add_tracks([make_track()])
            raise asyncio.CancelledError

    assert await _tracks(database) == []


async def test_rollback_is_safe_repeatedly(database: Database) -> None:
    async with database.unit_of_work() as unit:
        await unit.tracks.add_tracks([make_track()])
        await unit.rollback()
        await unit.rollback()

    assert await _tracks(database) == []


async def test_commit_outside_context_fails(database: Database) -> None:
    unit = database.unit_of_work()

    with pytest.raises(UnitOfWorkStateError):
        await unit.commit()


async def test_commit_failure_rolls_back(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with database.unit_of_work() as unit:
        await unit.tracks.add_tracks([make_track()])

        async def fail() -> None:
            raise SQLAlchemyError("commit failed")

        session = unit._session
        assert session is not None
        monkeypatch.setattr(session, "commit", fail)
        with pytest.raises(DatabaseTransactionError):
            await unit.commit()

    assert await _tracks(database) == []


async def test_repositories_do_not_commit(database: Database) -> None:
    async with database.unit_of_work() as unit:
        await unit.tracks.add_tracks([make_track()])
        await unit.playlists.add_playlists([make_playlist()])

    async with database.unit_of_work() as unit:
        assert (await unit.tracks.find(TrackQuery())).tracks == []
        assert list(await unit.playlists.find(PlaylistQuery())) == []


async def test_detached_objects_keep_loaded_state(database: Database) -> None:
    track = make_track(locations=frozenset())
    async with database.unit_of_work() as unit:
        await unit.tracks.add_tracks([track])
        await unit.commit()

    async with database.unit_of_work() as unit:
        found = (await unit.tracks.find(TrackQuery())).tracks[0]
        playlist = make_playlist(tracks=TrackList([found]))
        await unit.playlists.add_playlists([playlist])
        await unit.commit()

    async with database.unit_of_work() as unit:
        detached = (await unit.tracks.find(TrackQuery())).tracks[0]
        detached_playlist = (await unit.playlists.find(PlaylistQuery()))[0]

    assert detached.tags.artist == "Artist"
    assert detached.locations == frozenset()
    assert detached_playlist.tracks.tracks[0].tags.artist == "Artist"
    assert detached_playlist.tracks.tracks[0].locations == frozenset()
