"""Final full-sync database transaction: target ingest plus track cleanup."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import text

from factories.paths import make_location
from factories.playlists import make_playlist
from factories.tracks import make_track, make_track_list
from syncope.db.database import Database
from syncope.domain.playlists.filters import PlaylistQuery
from syncope.domain.tracks.models import TrackId, TrackList, TrackLocationObservation

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


async def test_deleted_playlist_releases_track_references_before_track_cleanup(database: Database) -> None:
    track = make_track(
        filename="gone.mp3",
        track_id=TrackId("gone"),
        locations=frozenset({make_location("phone", "/storage/emulated/0/Music/gone.mp3")}),
    )
    playlist = make_playlist(
        name="Mix",
        location=make_location("phone", "/storage/emulated/0/Music/Playlists/Mix.m3u8"),
        tracks=make_track_list(track),
    )
    async with database.unit_of_work() as uow:
        await uow.tracks.add_tracks([track])
        await uow.playlists.add_playlists([playlist])
        await uow.commit()

    async with database.unit_of_work() as uow:
        removed = await uow.playlists.remove_playlist_locations(
            (make_location("phone", "/storage/emulated/0/Music/Playlists/Mix.m3u8"),)
        )
        deleted = await uow.deletion.hard_delete_tracks((track.track_id,))
        await uow.commit()
    assert removed == 1
    assert deleted == 1
    async with database.unit_of_work() as uow:
        assert await uow.playlists.find(PlaylistQuery()) == []
    async with database.engine.begin() as connection:
        remaining = await connection.execute(text("SELECT COUNT(*) FROM playlist_entries"))
        assert remaining.scalar_one() == 0


async def test_ingest_and_delete_commit_together(database: Database) -> None:
    source = make_track(
        filename="source.mp3",
        track_id=TrackId("source"),
        locations=frozenset({make_location("pc", r"C:\Music\source.mp3")}),
    )
    victim = make_track(
        filename="victim.mp3",
        track_id=TrackId("victim"),
        locations=frozenset({make_location("pc", r"C:\Music\victim.mp3")}),
    )
    playlist = make_playlist(tracks=make_track_list(source, victim))
    async with database.unit_of_work() as uow:
        await uow.tracks.add_tracks([source, victim])
        await uow.playlists.add_playlists([playlist])
        await uow.commit()

    target = make_location("phone", "/storage/emulated/0/Music/source.mp3")
    observation = TrackLocationObservation(
        location=target,
        size=4,
        modified_at=NOW,
        last_observed_at=NOW,
        source_task_id="task",
    )
    async with database.unit_of_work() as uow:
        inserted = await uow.catalog.ingest_locations(source.track_id, (observation,))
        deleted = await uow.deletion.hard_delete_tracks((victim.track_id,))
        await uow.commit()
    assert inserted == 1
    assert deleted == 1

    async with database.unit_of_work() as uow:
        owners = await uow.catalog.lookup_locations([(target.device_id, target.raw_path)])
        playlists = await uow.playlists.find(PlaylistQuery())
    assert owners
    owner = next(iter(owners.values()))
    assert owner.track_id == source.track_id
    stored = next(iter(playlists))
    assert [track.track_id for track in stored.tracks] == [source.track_id]
    assert stored.tracks == TrackList([source])
