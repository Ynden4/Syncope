"""Unit tests for domain <-> ORM mapping."""

import json
from pathlib import PurePosixPath

import pytest

from factories.paths import make_location, make_relative
from factories.playlists import make_playlist
from factories.tracks import make_tags, make_track
from syncope.db.errors import DatabaseMappingError, DuplicateLocationError
from syncope.db.mappers.playlists import playlist_to_domain, playlist_to_row
from syncope.db.mappers.tracks import track_to_domain, track_to_row
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.models import PlaylistFormat
from syncope.domain.tracks.models import TrackFormat, TrackList, TrackMetaHash, TrackTags


def test_track_round_trip_all_fields() -> None:
    tags = TrackTags(
        artist="Артист",
        title="Title",
        album="Album",
        album_artist="Album Artist",
        year=2020,
        track_number=3,
        disc_number=2,
        bitrate=320,
        format=TrackFormat.FLAC,
    )
    track = make_track(
        filename="song.flac",
        duration=245,
        tags=tags,
        locations=frozenset(
            {
                make_location("pc", r"C:\Music\Artist\song.flac"),
                make_location("phone", "/storage/emulated/0/Music/Artist/song.flac"),
            }
        ),
        is_deleted=True,
    )

    restored = track_to_domain(track_to_row(track))

    assert restored == track
    assert restored.filename == "song.flac"
    assert restored.duration.value == 245
    assert restored.tags == tags
    assert restored.locations == track.locations
    assert restored.is_deleted is True


def test_unscanned_track_keeps_none() -> None:
    row = track_to_row(make_track(locations=None))

    assert row.locations_scanned is False
    assert row.locations == []
    assert track_to_domain(row).locations is None


def test_scanned_empty_track_keeps_empty_frozenset() -> None:
    row = track_to_row(make_track(locations=frozenset()))

    assert row.locations_scanned is True
    assert row.locations == []
    assert track_to_domain(row).locations == frozenset()


def test_duplicate_physical_locations_are_rejected() -> None:
    locations = frozenset(
        {
            make_location("pc", r"C:\Music\A.mp3"),
            make_location("pc", "c:/music/a.mp3"),
        }
    )

    with pytest.raises(DuplicateLocationError):
        track_to_row(make_track(locations=locations))


def test_meta_hash_is_not_unique() -> None:
    first = make_track(tags=make_tags(artist="Artist", title="Title"))
    second = make_track(tags=make_tags(artist="Artist", title="Title"))

    assert track_to_row(first).meta_hash == track_to_row(second).meta_hash
    assert track_to_row(first).track_id != track_to_row(second).track_id


def test_playlist_round_trip_preserves_order_and_repetitions() -> None:
    first = make_track(filename="one.mp3")
    second = make_track(filename="two.mp3")
    playlist = make_playlist(
        name="Мой Микс",
        filename="mix.m3u8",
        tracks=TrackList([first, second, first]),
        relative_path=make_relative("Mix/mix.m3u8"),
        playlist_format=PlaylistFormat.M3U8,
    )

    row = playlist_to_row(playlist)
    assert row.name_fold == "мой микс".casefold()
    assert row.relative_path == "Mix/mix.m3u8"
    assert [entry.position for entry in row.entries] == [0, 1, 2]

    track_rows = [track_to_row(first), track_to_row(second), track_to_row(first)]
    for entry, track_row in zip(row.entries, track_rows, strict=True):
        entry.track = track_row
    restored = playlist_to_domain(row)

    assert restored == playlist
    assert [track.track_id.value for track in restored.tracks] == [
        first.track_id.value,
        second.track_id.value,
        first.track_id.value,
    ]


def test_track_with_locations_but_unscanned_is_mapping_error() -> None:
    row = track_to_row(make_track(locations=frozenset({make_location()})))
    row.locations_scanned = False

    with pytest.raises(DatabaseMappingError):
        track_to_domain(row)


def test_unknown_track_format_is_mapping_error() -> None:
    row = track_to_row(make_track())
    row.format = "unknown"

    with pytest.raises(DatabaseMappingError):
        track_to_domain(row)


def test_unknown_playlist_format_is_mapping_error() -> None:
    row = playlist_to_row(make_playlist())
    row.format = "unknown"

    with pytest.raises(DatabaseMappingError):
        playlist_to_domain(row)


def test_playlist_relative_path_is_posix() -> None:
    row = playlist_to_row(make_playlist(relative_path=make_relative("A/B/mix.m3u8")))

    restored = playlist_to_domain(row)

    assert restored.relative_path.value == PurePosixPath("A/B/mix.m3u8")
    assert isinstance(restored.location, DeviceLocation)


def test_empty_device_id_is_mapping_error() -> None:
    row = track_to_row(make_track(locations=frozenset({make_location()})))
    row.locations[0].device_id = ""

    with pytest.raises(DatabaseMappingError):
        track_to_domain(row)


def test_raw_tags_round_trip_and_do_not_change_meta_hash() -> None:
    tags = TrackTags(
        artist="Artist",
        title="Title",
        raw_tags=(("genre", ("Rock", "Pop")), ("comment", ("Hello",))),
    )
    track = make_track(tags=tags)
    row = track_to_row(track)

    assert row.raw_tags is not None
    assert json.loads(row.raw_tags) == {"genre": ["Rock", "Pop"], "comment": ["Hello"]}
    restored = track_to_domain(row)
    assert restored.tags.raw_tags == tags.raw_tags
    assert restored.meta_hash == TrackMetaHash.from_meta("Artist", "Title", track.duration)


def test_legacy_null_raw_tags_map_to_empty() -> None:
    row = track_to_row(make_track(tags=TrackTags(artist="Artist", title="Title")))
    row.raw_tags = None

    assert track_to_domain(row).tags.raw_tags == ()


def test_malformed_raw_tags_json_is_mapping_error() -> None:
    row = track_to_row(make_track())
    row.raw_tags = "{not-json"

    with pytest.raises(DatabaseMappingError):
        track_to_domain(row)


def test_out_of_bounds_raw_tags_are_mapping_error() -> None:
    row = track_to_row(make_track())
    row.raw_tags = json.dumps({"genre": ["x" * 513]})

    with pytest.raises(DatabaseMappingError):
        track_to_domain(row)
