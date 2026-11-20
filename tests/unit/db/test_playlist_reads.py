"""Focused playlist read queries and physical identity lookup."""

from __future__ import annotations

from factories.paths import make_location
from factories.playlists import make_playlist
from factories.tracks import make_track
from syncope.application.dto.playlists import PlaylistCursor
from syncope.db.database import Database
from syncope.domain.devices.models import DeviceId
from syncope.domain.playlists.models import PlaylistId
from syncope.domain.tracks.models import TrackId, TrackList


async def add(database: Database, *playlists: object) -> None:
    async with database.unit_of_work() as uow:
        await uow.playlists.add_playlists(list(playlists))  # type: ignore[arg-type]
        await uow.commit()


async def add_tracks(database: Database, *tracks: object) -> None:
    async with database.unit_of_work() as uow:
        await uow.tracks.add_tracks(list(tracks))  # type: ignore[arg-type]
        await uow.commit()


async def test_list_page_counts_repeats_and_orders_by_playlist_id(database: Database) -> None:
    first_track = make_track(track_id=TrackId("one"))
    second_track = make_track(track_id=TrackId("two"))
    await add_tracks(database, first_track, second_track)
    first = make_playlist(
        playlist_id=PlaylistId("b"),
        location=make_location("pc", r"C:\Music\B\b.m3u8"),
        tracks=TrackList([first_track, second_track, first_track]),
    )
    second = make_playlist(
        playlist_id=PlaylistId("a"),
        location=make_location("pc", r"C:\Music\A\a.m3u8"),
        tracks=TrackList([second_track]),
    )
    await add(database, first, second)

    async with database.unit_of_work() as uow:
        page = await uow.playlist_reads.list_page(device_id=None, limit=1, cursor=None)
    assert [item.playlist_id.value for item in page.items] == ["a"]
    assert page.items[0].track_count == 1
    assert page.next_cursor == PlaylistCursor(PlaylistId("a"))

    async with database.unit_of_work() as uow:
        rest = await uow.playlist_reads.list_page(device_id=None, limit=10, cursor=page.next_cursor)
    assert [item.playlist_id.value for item in rest.items] == ["b"]
    assert rest.items[0].track_count == 3
    assert rest.next_cursor is None


async def test_get_details_keeps_positions_and_missing_returns_none(database: Database) -> None:
    track = make_track(track_id=TrackId("one"))
    await add_tracks(database, track)
    playlist = make_playlist(
        playlist_id=PlaylistId("one"),
        tracks=TrackList([track, track]),
        location=make_location("pc", r"C:\Music\One\one.m3u8"),
    )
    await add(database, playlist)

    async with database.unit_of_work() as uow:
        details = await uow.playlist_reads.get_details(PlaylistId("one"))
        missing = await uow.playlist_reads.get_details(PlaylistId("missing"))
    assert details is not None
    assert [(item.position, item.track_id.value) for item in details.entries] == [(0, "one"), (1, "one")]
    assert details.header.track_count == 2
    assert missing is None


async def test_find_id_by_location_uses_platform_keys(database: Database) -> None:
    playlist = make_playlist(
        playlist_id=PlaylistId("one"),
        location=make_location("pc", r"C:\Music\Mix\mix.m3u8"),
    )
    await add(database, playlist)
    async with database.unit_of_work() as uow:
        found = await uow.playlists.find_id_by_location(make_location("pc", "c:/music/mix/MIX.m3u8"))
        missing = await uow.playlists.find_id_by_location(make_location("pc", r"C:\Music\Other\other.m3u8"))
    assert found == PlaylistId("one")
    assert missing is None


async def test_device_filter_returns_empty_page_for_unknown_device(database: Database) -> None:
    playlist = make_playlist(
        playlist_id=PlaylistId("one"),
        location=make_location("pc", r"C:\Music\Mix\mix.m3u8"),
    )
    await add(database, playlist)
    async with database.unit_of_work() as uow:
        page = await uow.playlist_reads.list_page(device_id=DeviceId("missing"), limit=50, cursor=None)
    assert page.items == () and page.next_cursor is None
