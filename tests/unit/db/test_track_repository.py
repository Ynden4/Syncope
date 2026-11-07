"""Unit tests for the SQL track repository."""

from pathlib import PurePosixPath

import pytest
from sqlalchemy import text

from factories.devices import make_windows_device
from factories.paths import make_canonical, make_location, make_relative
from factories.playlists import make_playlist
from factories.tracks import make_tags, make_track
from syncope.db.database import Database
from syncope.db.errors import (
    DuplicateTrackError,
    TrackNotFoundError,
    UnsupportedTrackFilterError,
)
from syncope.db.repositories.resolver import DeviceLocationResolver
from syncope.domain.paths.models import RelativePath
from syncope.domain.playlists.models import PlaylistFormat
from syncope.domain.sorting import SortOrder
from syncope.domain.tracks.filters import (
    CanonicalTrackLocationFilter,
    DeviceTrackLocationFilter,
    DurationTrackFilter,
    FilenameTrackFilter,
    FormatTrackFilter,
    LimitTrackFilter,
    RegexTarget,
    RegexTrackFilter,
    RelativeTrackLocationFilter,
    SortTracksFilter,
    TagTrackFilter,
    TrackInPlaylistFilter,
    TrackQuery,
    TrackSortField,
    YearTrackFilter,
)
from syncope.domain.tracks.models import TrackFormat, TrackId, TrackList


async def add_tracks(database: Database, *tracks: object) -> None:
    async with database.unit_of_work() as unit:
        await unit.tracks.add_tracks(list(tracks))  # type: ignore[arg-type]
        await unit.commit()


async def find(database: Database, query: TrackQuery) -> list[object]:
    async with database.unit_of_work() as unit:
        return list((await unit.tracks.find(query)).tracks)


async def test_add_and_find_round_trip(database: Database) -> None:
    track = make_track(
        filename="song.flac",
        duration=200,
        tags=make_tags(artist="Артист", title="Title", album="Album", track_format=TrackFormat.FLAC),
        locations=frozenset({make_location()}),
    )

    await add_tracks(database, track)

    found = await find(database, TrackQuery())
    assert len(found) == 1
    assert found[0] == track
    assert found[0].tags == track.tags  # type: ignore[attr-defined]
    assert found[0].locations == track.locations  # type: ignore[attr-defined]


async def test_duplicate_id_in_batch_is_rejected(database: Database) -> None:
    first = make_track(track_id=TrackId("same"))
    second = make_track(track_id=TrackId("same"))

    with pytest.raises(DuplicateTrackError):
        await add_tracks(database, first, second)


async def test_duplicate_id_in_database_is_rejected(database: Database) -> None:
    await add_tracks(database, make_track(track_id=TrackId("same")))

    with pytest.raises(DuplicateTrackError):
        await add_tracks(database, make_track(track_id=TrackId("same")))


async def test_save_updates_scalars_and_locations(database: Database) -> None:
    original = make_track(
        filename="old.mp3",
        duration=100,
        tags=make_tags(artist="Old", title="Old"),
        locations=frozenset({make_location("pc", r"C:\Music\old.mp3")}),
    )
    await add_tracks(database, original)
    updated = make_track(
        filename="new.flac",
        duration=300,
        tags=make_tags(artist="New", title="New", album="Album"),
        locations=frozenset({make_location("phone", "/storage/new.flac")}),
        track_id=original.track_id,
        is_deleted=True,
    )

    async with database.unit_of_work() as unit:
        await unit.tracks.save_tracks([updated])
        await unit.commit()

    found = await find(database, TrackQuery(include_deleted=True))
    assert len(found) == 1
    assert found[0].filename == "new.flac"  # type: ignore[attr-defined]
    assert found[0].duration.value == 300  # type: ignore[attr-defined]
    assert found[0].tags.artist == "New"  # type: ignore[attr-defined]
    assert found[0].locations == updated.locations  # type: ignore[attr-defined]
    assert found[0].is_deleted is True  # type: ignore[attr-defined]


async def test_save_missing_track_fails(database: Database) -> None:
    async with database.unit_of_work() as unit:
        with pytest.raises(TrackNotFoundError):
            await unit.tracks.save_tracks([make_track()])


async def test_save_empty_is_noop(database: Database) -> None:
    async with database.unit_of_work() as unit:
        await unit.tracks.save_tracks([])


async def test_remove_is_idempotent_soft_delete(database: Database) -> None:
    track = make_track(locations=frozenset({make_location()}))
    await add_tracks(database, track)

    async with database.unit_of_work() as unit:
        await unit.tracks.remove_tracks([track.track_id, track.track_id, TrackId("missing")])
        await unit.commit()

    assert await find(database, TrackQuery()) == []
    deleted = await find(database, TrackQuery(include_deleted=True))
    assert len(deleted) == 1
    assert deleted[0].is_deleted is True  # type: ignore[attr-defined]
    assert deleted[0].locations == track.locations  # type: ignore[attr-defined]

    async with database.unit_of_work() as unit:
        await unit.tracks.remove_tracks([track.track_id])
        await unit.commit()


async def test_presence_none_and_empty_are_distinct(database: Database) -> None:
    unscanned = make_track(track_id=TrackId("unscanned"), locations=None)
    absent = make_track(track_id=TrackId("absent"), locations=frozenset())
    await add_tracks(database, unscanned, absent)

    found = {track.track_id.value: track for track in await find(database, TrackQuery())}
    assert found["unscanned"].locations is None  # type: ignore[attr-defined]
    assert found["absent"].locations == frozenset()  # type: ignore[attr-defined]


async def test_duration_filename_tag_year_format_filters(database: Database) -> None:
    first = make_track(
        filename="Песня.MP3",
        duration=100,
        tags=make_tags(artist="Артист", title="Песня", album="Альбом", year=2020, track_format=TrackFormat.MP3),
    )
    second = make_track(
        filename="other.flac",
        duration=200,
        tags=make_tags(artist="Other", title="Other", album=None, track_format=TrackFormat.FLAC),
        track_id=TrackId("second"),
    )
    await add_tracks(database, first, second)

    assert [item.track_id for item in await find(database, TrackQuery((DurationTrackFilter(100),)))] == [first.track_id]
    assert [item.track_id for item in await find(database, TrackQuery((FilenameTrackFilter("песня.mp3"),)))] == [
        first.track_id
    ]
    assert [
        item.track_id for item in await find(database, TrackQuery((TagTrackFilter(artist="артист", title="ПЕСНЯ"),)))
    ] == [first.track_id]
    assert [item.track_id for item in await find(database, TrackQuery((FormatTrackFilter(TrackFormat.FLAC),)))] == [
        second.track_id
    ]
    assert [item.track_id for item in await find(database, TrackQuery((YearTrackFilter(2020),)))] == [first.track_id]
    assert [
        item.track_id
        for item in await find(
            database,
            TrackQuery((DurationTrackFilter(100), FilenameTrackFilter("песня.mp3"))),
        )
    ] == [first.track_id]


async def test_device_location_filter_is_platform_aware(database: Database) -> None:
    windows = make_track(
        track_id=TrackId("windows"),
        locations=frozenset({make_location("pc", r"C:\Music\A.mp3")}),
    )
    posix = make_track(
        track_id=TrackId("posix"),
        locations=frozenset({make_location("phone", "/Music/A.mp3")}),
    )
    await add_tracks(database, windows, posix)

    windows_result = await find(
        database,
        TrackQuery((DeviceTrackLocationFilter(make_location("pc", "c:/music/a.mp3")),)),
    )
    posix_result = await find(
        database,
        TrackQuery((DeviceTrackLocationFilter(make_location("phone", "/music/a.mp3")),)),
    )

    assert [item.track_id for item in windows_result] == [windows.track_id]
    assert posix_result == []


async def test_relative_location_filter_uses_components(database: Database) -> None:
    windows = make_track(
        track_id=TrackId("windows"),
        locations=frozenset({make_location("pc", r"C:\Music\Artist\song.mp3")}),
    )
    posix = make_track(
        track_id=TrackId("posix"),
        locations=frozenset({make_location("phone", "/storage/Music/Artist/song.mp3")}),
    )
    await add_tracks(database, windows, posix)

    both = await find(
        database,
        TrackQuery((RelativeTrackLocationFilter(make_relative("Artist/song.mp3")),)),
    )
    windows_only = await find(
        database,
        TrackQuery((RelativeTrackLocationFilter(make_relative("artist/song.mp3")),)),
    )

    assert {item.track_id for item in both} == {windows.track_id, posix.track_id}
    assert [item.track_id for item in windows_only] == [windows.track_id]


async def test_empty_relative_location_filter_is_unsupported(database: Database) -> None:
    with pytest.raises(UnsupportedTrackFilterError):
        await find(
            database,
            TrackQuery((RelativeTrackLocationFilter(RelativePath(PurePosixPath("."))),)),
        )


async def test_canonical_filter_requires_resolver(database: Database) -> None:
    track = make_track(locations=frozenset({make_location("pc", r"C:\Music\Artist\song.mp3")}))
    await add_tracks(database, track)

    with pytest.raises(UnsupportedTrackFilterError):
        await find(database, TrackQuery((CanonicalTrackLocationFilter(make_canonical()),)))


async def test_canonical_filter_with_resolver(database: Database) -> None:
    track = make_track(locations=frozenset({make_location("pc", r"C:\Music\Artist\song.mp3")}))
    await add_tracks(database, track)
    resolver = DeviceLocationResolver([make_windows_device()])
    resolving = Database(database.url, location_resolver=resolver)
    try:
        async with resolving.unit_of_work() as unit:
            found = await unit.tracks.find(TrackQuery((CanonicalTrackLocationFilter(make_canonical()),)))
        assert [item.track_id for item in found] == [track.track_id]
    finally:
        await resolving.close()


async def test_track_in_playlist_filter(database: Database) -> None:
    track = make_track()
    playlist = make_playlist(tracks=TrackList([track]))
    other = make_playlist(
        name="Other",
        location=make_location("pc", r"C:\Music\Other\other.m3u8"),
        playlist_format=PlaylistFormat.M3U8,
    )
    async with database.unit_of_work() as unit:
        await unit.tracks.add_tracks([track])
        await unit.playlists.add_playlists([playlist, other])
        await unit.commit()

    found = await find(database, TrackQuery((TrackInPlaylistFilter((playlist.playlist_id,)),)))
    missing = await find(database, TrackQuery((TrackInPlaylistFilter((other.playlist_id,)),)))

    assert [item.track_id for item in found] == [track.track_id]
    assert missing == []


async def test_sort_and_limit_apply_in_order(database: Database) -> None:
    tracks = [
        make_track(filename="b.mp3", duration=100, track_id=TrackId("b")),
        make_track(filename="a.mp3", duration=200, track_id=TrackId("a")),
        make_track(filename="c.mp3", duration=100, track_id=TrackId("c")),
    ]
    await add_tracks(database, *tracks)

    found = await find(
        database,
        TrackQuery(
            (
                SortTracksFilter(TrackSortField.DURATION, SortOrder.DESCENDING),
                SortTracksFilter(TrackSortField.FILENAME),
                LimitTrackFilter(2),
            )
        ),
    )

    assert [item.track_id.value for item in found] == ["a", "b"]


async def test_sort_tie_break_uses_track_id(database: Database) -> None:
    tracks = [
        make_track(duration=100, track_id=TrackId("c")),
        make_track(duration=100, track_id=TrackId("a")),
        make_track(duration=100, track_id=TrackId("b")),
    ]
    await add_tracks(database, *tracks)

    found = await find(database, TrackQuery((SortTracksFilter(TrackSortField.DURATION),)))

    assert [item.track_id.value for item in found] == ["a", "b", "c"]


async def test_include_deleted(database: Database) -> None:
    track = make_track(is_deleted=True)
    await add_tracks(database, track)

    assert await find(database, TrackQuery()) == []
    assert [item.track_id for item in await find(database, TrackQuery(include_deleted=True))] == [track.track_id]


@pytest.mark.parametrize(
    ("target", "pattern"),
    [
        (RegexTarget.FILENAME, "needle"),
        (RegexTarget.ARTIST, "needle"),
        (RegexTarget.TITLE, "needle"),
        (RegexTarget.ALBUM, "needle"),
        (RegexTarget.RAW_PATH, "needle"),
    ],
)
async def test_regex_targets(database: Database, target: RegexTarget, pattern: str) -> None:
    matching = make_track(
        filename="needle.mp3" if target is RegexTarget.FILENAME else "other.mp3",
        tags=make_tags(
            artist="needle" if target is RegexTarget.ARTIST else "Artist",
            title="needle" if target is RegexTarget.TITLE else "Title",
            album="needle" if target is RegexTarget.ALBUM else "Album",
        ),
        locations=(
            frozenset({make_location("pc", r"C:\Music\needle.mp3")}) if target is RegexTarget.RAW_PATH else frozenset()
        ),
    )
    other = make_track(
        filename="other.mp3",
        track_id=TrackId("other"),
        tags=make_tags(artist="Artist", title="Title", album="Album"),
        locations=frozenset({make_location("pc", r"C:\Music\other.mp3")}),
    )
    await add_tracks(database, matching, other)

    found = await find(database, TrackQuery((RegexTrackFilter(pattern, target),)))

    assert [item.track_id for item in found] == [matching.track_id]


async def test_regex_is_case_sensitive_by_default(database: Database) -> None:
    track = make_track(filename="Needle.mp3")
    await add_tracks(database, track)

    assert await find(database, TrackQuery((RegexTrackFilter("needle", RegexTarget.FILENAME),))) == []
    assert [
        item.track_id
        for item in await find(database, TrackQuery((RegexTrackFilter("(?i)needle", RegexTarget.FILENAME),)))
    ] == [track.track_id]


async def test_regex_does_not_match_none_values(database: Database) -> None:
    track = make_track(tags=make_tags(artist=None, title="Title", album=None))
    await add_tracks(database, track)

    assert await find(database, TrackQuery((RegexTrackFilter(".", RegexTarget.ARTIST),))) == []


async def test_regex_large_batch_uses_temp_table(database: Database) -> None:
    tracks = [make_track(filename=f"track-{index:04d}.mp3", track_id=TrackId(f"t{index}")) for index in range(520)]
    await add_tracks(database, *tracks)

    found = await find(database, TrackQuery((RegexTrackFilter(r"track-05\d\d", RegexTarget.FILENAME),)))

    assert len(found) == 20


async def test_regex_with_sort_and_limit(database: Database) -> None:
    tracks = [make_track(filename=f"needle-{index}.mp3", track_id=TrackId(f"n{index}")) for index in range(3)]
    await add_tracks(database, *tracks)

    found = await find(
        database,
        TrackQuery(
            (
                RegexTrackFilter("needle", RegexTarget.FILENAME),
                SortTracksFilter(TrackSortField.FILENAME, SortOrder.DESCENDING),
                LimitTrackFilter(2),
            )
        ),
    )

    assert [track.filename for track in found] == ["needle-2.mp3", "needle-1.mp3"]  # type: ignore[attr-defined]


async def test_multiple_regex_filters_are_combined(database: Database) -> None:
    tracks = [
        make_track(filename="needle-1.mp3", track_id=TrackId("n1")),
        make_track(filename="needle-2.mp3", track_id=TrackId("n2")),
    ]
    await add_tracks(database, *tracks)

    found = await find(
        database,
        TrackQuery(
            (
                RegexTrackFilter("needle", RegexTarget.FILENAME),
                RegexTrackFilter("2", RegexTarget.FILENAME),
            )
        ),
    )

    assert [track.track_id.value for track in found] == ["n2"]  # type: ignore[attr-defined]


async def test_large_save_and_remove_batches(database: Database) -> None:
    tracks = [make_track(filename=f"old-{index}.mp3", track_id=TrackId(f"t{index}")) for index in range(520)]
    await add_tracks(database, *tracks)
    updated = [
        make_track(filename=f"new-{index}.mp3", track_id=TrackId(f"t{index}"), locations=frozenset())
        for index in range(520)
    ]

    async with database.unit_of_work() as unit:
        await unit.tracks.save_tracks(updated)
        await unit.commit()

    found = await find(database, TrackQuery())
    assert len(found) == 520
    assert all(track.filename.startswith("new-") for track in found)  # type: ignore[attr-defined]

    async with database.unit_of_work() as unit:
        await unit.tracks.remove_tracks([track.track_id for track in updated])
        await unit.commit()

    assert await find(database, TrackQuery()) == []
    assert len(await find(database, TrackQuery(include_deleted=True))) == 520


async def test_find_returns_detached_objects(database: Database) -> None:
    track = make_track(locations=frozenset({make_location()}))
    await add_tracks(database, track)

    async with database.unit_of_work() as unit:
        found = (await unit.tracks.find(TrackQuery())).tracks[0]

    assert found.tags.artist == "Artist"
    assert found.locations == track.locations


async def test_meta_hash_is_indexed_but_not_unique(database: Database) -> None:
    first = make_track(track_id=TrackId("first"))
    second = make_track(track_id=TrackId("second"))
    await add_tracks(database, first, second)

    async with database.engine.connect() as connection:
        result = await connection.execute(
            text("SELECT COUNT(*) FROM tracks WHERE meta_hash = :hash"),
            {"hash": first.meta_hash.value},
        )
    assert result.scalar_one() == 2
