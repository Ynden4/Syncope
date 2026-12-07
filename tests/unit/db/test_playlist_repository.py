"""Unit tests for the SQL playlist repository."""

import pytest
from sqlalchemy import text

from factories.paths import make_location
from factories.playlists import make_playlist
from factories.tracks import make_track
from syncope.db.database import Database
from syncope.db.errors import (
    DuplicatePlaylistError,
    MissingTrackReferenceError,
    PlaylistLocationConflictError,
    PlaylistNotFoundError,
)
from syncope.domain.paths.models import location_keys_from_raw
from syncope.domain.playlists.filters import (
    FormatPlaylistFilter,
    NamePlaylistFilter,
    PlaylistLocationFilter,
    PlaylistQuery,
    PlaylistsContainingTrackFilter,
    PlaylistSortField,
    RegexPlaylistFilter,
    SortPlaylistsFilter,
    TrackCountPlaylistFilter,
)
from syncope.domain.playlists.models import PlaylistFormat, PlaylistId
from syncope.domain.sorting import SortOrder
from syncope.domain.tracks.models import TrackId, TrackList


async def add_tracks(database: Database, *tracks: object) -> None:
    async with database.unit_of_work() as unit:
        await unit.tracks.add_tracks(list(tracks))  # type: ignore[arg-type]
        await unit.commit()


async def add_playlists(database: Database, *playlists: object) -> None:
    async with database.unit_of_work() as unit:
        await unit.playlists.add_playlists(list(playlists))  # type: ignore[arg-type]
        await unit.commit()


async def find_playlists(database: Database, query: PlaylistQuery) -> list[object]:
    async with database.unit_of_work() as unit:
        return list(await unit.playlists.find(query))


async def test_add_and_find_round_trip(database: Database) -> None:
    first = make_track(filename="one.mp3", track_id=TrackId("one"))
    second = make_track(filename="two.mp3", track_id=TrackId("two"))
    playlist = make_playlist(
        name="Мой Микс",
        filename="mix.m3u8",
        tracks=TrackList([first, second, first]),
        playlist_format=PlaylistFormat.M3U8,
    )
    await add_tracks(database, first, second)
    await add_playlists(database, playlist)

    found = await find_playlists(database, PlaylistQuery())

    assert len(found) == 1
    assert found[0] == playlist
    assert found[0].name == "Мой Микс"  # type: ignore[attr-defined]
    assert found[0].format is PlaylistFormat.M3U8  # type: ignore[attr-defined]
    assert [track.track_id.value for track in found[0].tracks] == ["one", "two", "one"]  # type: ignore[attr-defined]


async def test_duplicate_playlist_id_in_batch_is_rejected(database: Database) -> None:
    first = make_playlist(playlist_id=PlaylistId("same"))
    second = make_playlist(
        playlist_id=PlaylistId("same"),
        location=make_location("pc", r"C:\Music\Other\other.m3u8"),
    )

    with pytest.raises(DuplicatePlaylistError):
        await add_playlists(database, first, second)


async def test_duplicate_playlist_id_in_database_is_rejected(database: Database) -> None:
    await add_playlists(database, make_playlist(playlist_id=PlaylistId("same")))

    with pytest.raises(DuplicatePlaylistError):
        await add_playlists(database, make_playlist(playlist_id=PlaylistId("same")))


async def test_missing_track_reference_is_rejected(database: Database) -> None:
    playlist = make_playlist(tracks=TrackList([make_track(track_id=TrackId("missing"))]))

    with pytest.raises(MissingTrackReferenceError):
        await add_playlists(database, playlist)


async def test_windows_location_conflict_is_detected(database: Database) -> None:
    first = make_playlist(location=make_location("pc", r"C:\Music\Mix\mix.m3u8"))
    second = make_playlist(location=make_location("pc", "c:/music/mix/MIX.m3u8"))
    await add_playlists(database, first)

    with pytest.raises(PlaylistLocationConflictError):
        await add_playlists(database, second)


async def test_posix_location_is_case_sensitive(database: Database) -> None:
    first = make_playlist(location=make_location("phone", "/Music/Mix/mix.m3u8"))
    second = make_playlist(
        location=make_location("phone", "/Music/mix/mix.m3u8"),
        playlist_id=PlaylistId("second"),
    )

    await add_playlists(database, first, second)

    assert len(await find_playlists(database, PlaylistQuery())) == 2


async def test_location_conflict_inside_batch(database: Database) -> None:
    first = make_playlist(location=make_location("pc", r"C:\Music\Mix\mix.m3u8"))
    second = make_playlist(
        location=make_location("pc", r"C:\Music\Mix\mix.m3u8"),
        playlist_id=PlaylistId("second"),
    )

    with pytest.raises(PlaylistLocationConflictError):
        await add_playlists(database, first, second)


async def test_save_updates_scalars_tracks_and_location(database: Database) -> None:
    first = make_track(filename="one.mp3", track_id=TrackId("one"))
    second = make_track(filename="two.mp3", track_id=TrackId("two"))
    playlist = make_playlist(
        name="Old",
        filename="old.m3u8",
        tracks=TrackList([first]),
        location=make_location("pc", r"C:\Music\Old\old.m3u8"),
    )
    await add_tracks(database, first, second)
    await add_playlists(database, playlist)
    updated = make_playlist(
        name="New",
        filename="new.m3u8",
        tracks=TrackList([second, first, second]),
        location=make_location("phone", "/storage/Music/New/new.m3u8"),
        playlist_format=PlaylistFormat.M3U,
        playlist_id=playlist.playlist_id,
    )

    async with database.unit_of_work() as unit:
        await unit.playlists.save_playlists([updated])
        await unit.commit()

    found = (await find_playlists(database, PlaylistQuery()))[0]
    assert found.name == "New"  # type: ignore[attr-defined]
    assert found.filename == "new.m3u8"  # type: ignore[attr-defined]
    assert found.format is PlaylistFormat.M3U  # type: ignore[attr-defined]
    assert found.location == updated.location  # type: ignore[attr-defined]
    assert [track.track_id.value for track in found.tracks] == ["two", "one", "two"]  # type: ignore[attr-defined]


async def test_save_missing_playlist_fails(database: Database) -> None:
    async with database.unit_of_work() as unit:
        with pytest.raises(PlaylistNotFoundError):
            await unit.playlists.save_playlists([make_playlist()])


async def test_save_to_occupied_location_fails(database: Database) -> None:
    first = make_playlist(location=make_location("pc", r"C:\Music\First\first.m3u8"))
    second = make_playlist(location=make_location("pc", r"C:\Music\Second\second.m3u8"))
    await add_playlists(database, first, second)
    moved = make_playlist(
        playlist_id=first.playlist_id,
        location=second.location,
    )

    async with database.unit_of_work() as unit:
        with pytest.raises(PlaylistLocationConflictError):
            await unit.playlists.save_playlists([moved])


async def test_remove_cascades_entries(database: Database) -> None:
    track = make_track()
    playlist = make_playlist(tracks=TrackList([track, track]))
    await add_tracks(database, track)
    await add_playlists(database, playlist)

    async with database.unit_of_work() as unit:
        await unit.playlists.remove_playlists([playlist.playlist_id, playlist.playlist_id, PlaylistId("missing")])
        await unit.commit()

    assert await find_playlists(database, PlaylistQuery()) == []
    async with database.engine.connect() as connection:
        count = (await connection.execute(text("SELECT COUNT(*) FROM playlist_entries"))).scalar_one()
    assert count == 0


async def test_remove_playlist_locations_matches_android_aliases(database: Database) -> None:
    canonical = make_location("phone", "/storage/emulated/0/Music/Playlists/Mix.m3u8")
    other = make_location("phone", "/storage/emulated/0/Music/Playlists/Other.m3u8")
    playlist = make_playlist(name="Mix", location=canonical, playlist_id=PlaylistId("mix"))
    kept = make_playlist(name="Other", location=other, playlist_id=PlaylistId("other"))
    async with database.unit_of_work() as uow:
        await uow.playlists.add_playlists([playlist, kept])
        removed = await uow.playlists.remove_playlist_locations(
            (make_location("phone", "/sdcard/Music/Playlists/Mix.m3u8"),)
        )
        await uow.commit()
    assert removed == 1
    async with database.unit_of_work() as uow:
        playlists = await uow.playlists.find(PlaylistQuery())
    assert [item.playlist_id for item in playlists] == [PlaylistId("other")]


async def test_remove_playlist_locations_is_case_insensitive_on_windows(database: Database) -> None:
    playlist = make_playlist(
        name="Mix",
        location=make_location("pc", r"C:\Music\Playlists\Mix.m3u8"),
        playlist_id=PlaylistId("mix"),
    )
    async with database.unit_of_work() as uow:
        await uow.playlists.add_playlists([playlist])
        removed = await uow.playlists.remove_playlist_locations((make_location("pc", r"c:\music\playlists\mix.M3U8"),))
        await uow.commit()
    assert removed == 1
    async with database.unit_of_work() as uow:
        assert await uow.playlists.find(PlaylistQuery()) == []


async def test_name_format_and_location_filters(database: Database) -> None:
    first = make_playlist(
        name="Мой Микс",
        playlist_format=PlaylistFormat.M3U8,
        location=make_location("pc", r"C:\Music\Mix\mix.m3u8"),
    )
    second = make_playlist(
        name="Other",
        playlist_format=PlaylistFormat.PLS,
        location=make_location("phone", "/Music/Mix/other.pls"),
        playlist_id=PlaylistId("second"),
    )
    await add_playlists(database, first, second)

    assert [
        item.playlist_id for item in await find_playlists(database, PlaylistQuery((NamePlaylistFilter("мой микс"),)))
    ] == [first.playlist_id]
    assert [
        item.playlist_id
        for item in await find_playlists(database, PlaylistQuery((FormatPlaylistFilter(PlaylistFormat.PLS),)))
    ] == [second.playlist_id]
    assert [
        item.playlist_id
        for item in await find_playlists(
            database,
            PlaylistQuery((PlaylistLocationFilter(make_location("pc", "c:/music/mix/mix.m3u8")),)),
        )
    ] == [first.playlist_id]
    assert (
        await find_playlists(
            database,
            PlaylistQuery((PlaylistLocationFilter(make_location("phone", "/music/mix/other.pls")),)),
        )
        == []
    )


async def test_track_count_filter(database: Database) -> None:
    first = make_track(filename="one.mp3", track_id=TrackId("one"))
    second = make_track(filename="two.mp3", track_id=TrackId("two"))
    empty = make_playlist(
        name="Empty",
        location=make_location("pc", r"C:\Music\Empty\empty.m3u8"),
    )
    one = make_playlist(
        name="One",
        tracks=TrackList([first]),
        location=make_location("pc", r"C:\Music\One\one.m3u8"),
        playlist_id=PlaylistId("one"),
    )
    two = make_playlist(
        name="Two",
        tracks=TrackList([first, second]),
        location=make_location("pc", r"C:\Music\Two\two.m3u8"),
        playlist_id=PlaylistId("two"),
    )
    await add_tracks(database, first, second)
    await add_playlists(database, empty, one, two)

    found = await find_playlists(database, PlaylistQuery((TrackCountPlaylistFilter(min_tracks=1, max_tracks=2),)))

    assert {item.playlist_id.value for item in found} == {"one", "two"}


async def test_playlists_containing_track_filter(database: Database) -> None:
    first = make_track(filename="one.mp3", track_id=TrackId("one"))
    second = make_track(filename="two.mp3", track_id=TrackId("two"))
    first_playlist = make_playlist(
        name="First",
        tracks=TrackList([first]),
        location=make_location("pc", r"C:\Music\First\first.m3u8"),
    )
    second_playlist = make_playlist(
        name="Second",
        tracks=TrackList([second]),
        location=make_location("pc", r"C:\Music\Second\second.m3u8"),
        playlist_id=PlaylistId("second"),
    )
    await add_tracks(database, first, second)
    await add_playlists(database, first_playlist, second_playlist)

    found = await find_playlists(database, PlaylistQuery((PlaylistsContainingTrackFilter(first.track_id),)))

    assert [item.playlist_id for item in found] == [first_playlist.playlist_id]


async def test_sorting_and_tie_break(database: Database) -> None:
    first = make_track(filename="one.mp3", track_id=TrackId("one"))
    second = make_track(filename="two.mp3", track_id=TrackId("two"))
    playlists = [
        make_playlist(
            name="Same",
            filename="b.m3u8",
            tracks=TrackList([first, second]),
            location=make_location("pc", r"C:\Music\B\b.m3u8"),
            playlist_id=PlaylistId("b"),
        ),
        make_playlist(
            name="Same",
            filename="a.m3u8",
            tracks=TrackList([first]),
            location=make_location("pc", r"C:\Music\A\a.m3u8"),
            playlist_id=PlaylistId("a"),
        ),
    ]
    await add_tracks(database, first, second)
    await add_playlists(database, *playlists)

    by_name = await find_playlists(database, PlaylistQuery((SortPlaylistsFilter(PlaylistSortField.NAME),)))
    by_count = await find_playlists(
        database,
        PlaylistQuery((SortPlaylistsFilter(PlaylistSortField.TRACK_COUNT, SortOrder.DESCENDING),)),
    )

    assert [item.playlist_id.value for item in by_name] == ["a", "b"]
    assert [item.playlist_id.value for item in by_count] == ["b", "a"]


async def test_regex_name_filter(database: Database) -> None:
    first = make_playlist(name="Road Trip", location=make_location("pc", r"C:\Music\A\a.m3u8"))
    second = make_playlist(
        name="Chill",
        location=make_location("pc", r"C:\Music\B\b.m3u8"),
        playlist_id=PlaylistId("second"),
    )
    await add_playlists(database, first, second)

    found = await find_playlists(database, PlaylistQuery((RegexPlaylistFilter("Trip"),)))
    case_sensitive = await find_playlists(database, PlaylistQuery((RegexPlaylistFilter("TRIP"),)))
    case_insensitive = await find_playlists(database, PlaylistQuery((RegexPlaylistFilter("(?i)TRIP"),)))

    assert [item.playlist_id for item in found] == [first.playlist_id]
    assert case_sensitive == []
    assert [item.playlist_id for item in case_insensitive] == [first.playlist_id]


async def test_regex_large_batch_and_chunked_mutations(database: Database) -> None:
    playlists = [
        make_playlist(
            name=f"Mix-{index:04d}",
            filename=f"mix-{index}.m3u8",
            location=make_location("pc", rf"C:\Music\Mix\mix-{index}.m3u8"),
            playlist_id=PlaylistId(f"p{index}"),
        )
        for index in range(520)
    ]
    await add_playlists(database, *playlists)

    found = await find_playlists(database, PlaylistQuery((RegexPlaylistFilter(r"Mix-05\d\d"),)))
    assert len(found) == 20

    updated = [
        make_playlist(
            name=f"New-{index:04d}",
            filename=f"mix-{index}.m3u8",
            location=make_location("pc", rf"C:\Music\Mix\mix-{index}.m3u8"),
            playlist_id=PlaylistId(f"p{index}"),
        )
        for index in range(520)
    ]
    async with database.unit_of_work() as unit:
        await unit.playlists.save_playlists(updated)
        await unit.commit()

    assert len(await find_playlists(database, PlaylistQuery((NamePlaylistFilter("New-0001"),)))) == 1

    async with database.unit_of_work() as unit:
        await unit.playlists.remove_playlists([playlist.playlist_id for playlist in updated])
        await unit.commit()

    assert await find_playlists(database, PlaylistQuery()) == []


async def test_find_returns_detached_objects(database: Database) -> None:
    track = make_track(locations=frozenset({make_location()}))
    playlist = make_playlist(tracks=TrackList([track]))
    await add_tracks(database, track)
    await add_playlists(database, playlist)

    async with database.unit_of_work() as unit:
        found = (await unit.playlists.find(PlaylistQuery()))[0]

    assert found.tracks.tracks[0].tags.artist == "Artist"
    assert found.tracks.tracks[0].locations == track.locations


async def test_references_outside_selected_playlist_copies(database: Database) -> None:
    track = make_track(filename="one.mp3", track_id=TrackId("one"))
    selected = make_playlist(
        filename="selected.m3u8",
        tracks=TrackList([track]),
        location=make_location("pc", r"C:\Music\Lists\selected.m3u8"),
    )
    outside = make_playlist(
        filename="outside.m3u8",
        tracks=TrackList([track]),
        location=make_location("phone", "/storage/emulated/0/Music/Lists/outside.m3u8"),
    )
    await add_tracks(database, track)
    await add_playlists(database, selected, outside)
    selected_key = (
        selected.location.device_id.value,
        location_keys_from_raw(selected.location.raw_path).path_key,
    )
    async with database.unit_of_work() as unit:
        outside_ids = await unit.playlists.track_ids_referenced_outside(
            (track.track_id,),
            excluded_locations=(selected_key,),
        )
        inside_ids = await unit.playlists.track_ids_referenced_in(
            (track.track_id,),
            locations=(selected_key,),
        )
    assert outside_ids == frozenset({track.track_id.value})
    assert inside_ids == frozenset({track.track_id.value})
