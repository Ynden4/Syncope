"""Unit tests for track models (ADR-0006)."""

import dataclasses
import hashlib
import json
from dataclasses import replace

import pytest

from factories.devices import make_device_id
from factories.tracks import make_duration, make_tags, make_track
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.tracks.errors import InvalidTrackDurationError, TrackNotInListError
from syncope.domain.tracks.models import (
    Track,
    TrackDuration,
    TrackFormat,
    TrackId,
    TrackList,
    TrackMetaHash,
    TrackTags,
    _normalize_meta,
)


class TestTrackTags:
    """`TrackTags` is the immutable single source of editable metadata (ADR-0006)."""

    def test_defaults_to_no_tags(self) -> None:
        tags = TrackTags()

        assert tags == TrackTags(
            artist=None,
            title=None,
            album=None,
            album_artist=None,
            year=None,
            track_number=None,
            disc_number=None,
            bitrate=None,
            format=None,
        )

    def test_is_frozen(self) -> None:
        tags = TrackTags(artist="Artist")

        with pytest.raises(dataclasses.FrozenInstanceError):
            tags.artist = "Other"

    def test_compares_by_value(self) -> None:
        assert TrackTags(artist="Artist", title="Title") == TrackTags(artist="Artist", title="Title")
        assert TrackTags(artist="Artist") != TrackTags(artist="Other")


class TestTrackDuration:
    """`TrackDuration` holds whole seconds and renders them for the UI."""

    @pytest.mark.parametrize(
        ("seconds", "expected"),
        [
            (1, "0:01"),
            (59, "0:59"),
            (60, "1:00"),
            (125, "2:05"),
            (599, "9:59"),
            (3599, "59:59"),
            (3600, "1:00:00"),
            (3725, "1:02:05"),
            (86399, "23:59:59"),
            (360_000, "100:00:00"),
        ],
    )
    def test_get_duration_text(self, seconds: int, expected: str) -> None:
        assert TrackDuration(value=seconds).get_duration_text() == expected

    @pytest.mark.parametrize("seconds", [0, -1, -3600])
    def test_non_positive_duration_is_rejected(self, seconds: int) -> None:
        with pytest.raises(InvalidTrackDurationError):
            TrackDuration(value=seconds)

    def test_duration_is_frozen(self) -> None:
        duration = TrackDuration(value=10)

        with pytest.raises(dataclasses.FrozenInstanceError):
            duration.value = 20

    def test_durations_are_compared_by_value(self) -> None:
        assert TrackDuration(value=10) == TrackDuration(value=10)
        assert TrackDuration(value=10) != TrackDuration(value=11)


class TestNormalizeMeta:
    """Meta normalization used by the meta-hash: casefold plus whitespace collapsing."""

    def test_none_becomes_empty_string(self) -> None:
        assert _normalize_meta(None) == ""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [("Artist", "artist"), ("  ARTIST  ", "artist"), ("The\tArtist", "the artist")],
    )
    def test_casefold_and_strip(self, raw: str, expected: str) -> None:
        assert _normalize_meta(raw) == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [("The   Artist", "the artist"), (" a \n\t b ", "a b"), ("   ", "")],
    )
    def test_whitespace_is_collapsed(self, raw: str, expected: str) -> None:
        assert _normalize_meta(raw) == expected


class TestTrackMetaHash:
    """The non-unique lookup hint uses unambiguous normalized metadata."""

    def test_is_sha256_of_normalized_payload(self) -> None:
        duration = TrackDuration(value=200)
        expected = hashlib.sha256(json.dumps(["artist", "title", duration.value]).encode()).hexdigest()

        track_id = TrackMetaHash.from_meta("Artist", "Title", duration)

        assert track_id.value == expected

    def test_is_a_lowercase_hex_digest(self) -> None:
        value = TrackMetaHash.from_meta("Artist", "Title", make_duration()).value

        assert len(value) == 64
        assert value == value.lower()
        assert all(character in "0123456789abcdef" for character in value)

    def test_is_deterministic(self) -> None:
        duration = make_duration()

        assert TrackMetaHash.from_meta("Artist", "Title", duration) == TrackMetaHash.from_meta(
            "Artist", "Title", duration
        )

    def test_is_case_and_whitespace_insensitive(self) -> None:
        duration = make_duration()
        canonical = TrackMetaHash.from_meta("The Artist", "Title", duration)

        assert TrackMetaHash.from_meta("  the   artist ", " TITLE ", duration) == canonical

    def test_missing_meta_equals_empty_meta(self) -> None:
        duration = make_duration()

        assert TrackMetaHash.from_meta(None, None, duration) == TrackMetaHash.from_meta("", "", duration)

    def test_duration_changes_identity(self) -> None:
        assert TrackMetaHash.from_meta("Artist", "Title", make_duration(180)) != TrackMetaHash.from_meta(
            "Artist", "Title", make_duration(181)
        )

    @pytest.mark.parametrize(
        ("artist", "title"),
        [("Other Artist", "Title"), ("Artist", "Other Title"), (None, "Title"), ("Artist", None)],
    )
    def test_meta_changes_identity(self, artist: str | None, title: str | None) -> None:
        assert TrackMetaHash.from_meta(artist, title, make_duration()) != TrackMetaHash.from_meta(
            "Artist", "Title", make_duration()
        )

    def test_is_frozen(self) -> None:
        track_id = TrackMetaHash.from_meta("Artist", "Title", make_duration())

        with pytest.raises(dataclasses.FrozenInstanceError):
            track_id.value = "another"


class TestTrack:
    """`Track` combines metadata with device presence."""

    def test_meta_hash_matches_metadata(self) -> None:
        track = make_track(tags=make_tags(artist="Artist", title="Title"), duration=200)

        assert track.meta_hash == TrackMetaHash.from_meta("Artist", "Title", TrackDuration(value=200))

    def test_meta_hash_reads_artist_and_title_from_tags(self) -> None:
        track = make_track(tags=make_tags(artist="Tagged Artist", title="Tagged Title"))

        assert track.meta_hash == TrackMetaHash.from_meta("Tagged Artist", "Tagged Title", track.duration)
        assert track.tags.artist == "Tagged Artist"
        assert track.tags.title == "Tagged Title"

    def test_replacing_tags_changes_meta_hash_but_not_track_id(self) -> None:
        track = make_track()
        original_id, original_hash = track.track_id, track.meta_hash

        track.tags = replace(track.tags, title="Edited")

        assert track.track_id == original_id
        assert track.meta_hash != original_hash

    def test_tags_can_be_replaced_wholesale(self) -> None:
        track = make_track()
        tags = TrackTags(artist="Other", title="Song", album="Album")

        track.tags = tags

        assert track.tags is tags

    def test_tag_fields_cannot_be_assigned_in_place(self) -> None:
        track = make_track()

        with pytest.raises(dataclasses.FrozenInstanceError):
            track.tags.title = "Edited"

    def test_locations_default_to_unscanned(self) -> None:
        assert make_track().locations is None

    def test_unscanned_and_empty_presence_are_distinct(self) -> None:
        unscanned = make_track(locations=None)
        absent = make_track(locations=frozenset())

        assert unscanned.locations is None
        assert absent.locations == frozenset()
        assert unscanned.locations != absent.locations

    def test_locations_describe_presence(self) -> None:
        first = DeviceLocation(device_id=make_device_id("pc"), raw_path="C:/Music/a.mp3")
        second = DeviceLocation(device_id=make_device_id("phone"), raw_path="/storage/emulated/0/Music/a.mp3")

        track = make_track(locations=frozenset({first, second}))

        assert track.locations == frozenset({first, second})

    def test_tracks_with_equal_fields_have_distinct_identities(self) -> None:
        assert make_track() != make_track()

    def test_track_id_ignores_presence(self) -> None:
        track = make_track()
        original_id = track.track_id
        track.locations = frozenset()
        assert track.track_id == original_id

    def test_persisted_id_is_restored_independently_of_metadata(self) -> None:
        track = Track("song.mp3", make_duration(), track_id=TrackId("persisted"))
        assert track.track_id == TrackId("persisted")


class TestTrackFormat:
    """`TrackFormat` identifiers are bare lowercase extensions."""

    @pytest.mark.parametrize(
        ("track_format", "expected"),
        [
            (TrackFormat.MP3, "mp3"),
            (TrackFormat.FLAC, "flac"),
            (TrackFormat.OPUS, "opus"),
            (TrackFormat.AAC, "aac"),
            (TrackFormat.M4A, "m4a"),
            (TrackFormat.DSD, "dsd"),
            (TrackFormat.ALAC, "alac"),
        ],
    )
    def test_value_has_no_leading_dot(self, track_format: TrackFormat, expected: str) -> None:
        assert track_format.value == expected
        assert not track_format.value.startswith(".")

    def test_format_compares_with_plain_string(self) -> None:
        assert TrackFormat.FLAC == "flac"

    def test_all_formats_are_lowercase(self) -> None:
        for track_format in TrackFormat:
            assert track_format.value == track_format.value.lower()


class TestTrackList:
    """`TrackList` preserves ordered playlist entries including repetitions."""

    def test_add_tracks_preserves_order(self) -> None:
        first = make_track(filename="first.mp3")
        second = make_track(filename="second.mp3")
        track_list = TrackList(tracks=[])

        track_list.add_tracks(first, second)

        assert list(track_list) == [first, second]

    def test_add_tracks_preserves_repeated_entries(self) -> None:
        track = make_track()
        track_list = TrackList(tracks=[track])

        track_list.add_tracks(track, make_track())

        assert len(track_list) == 3

    def test_add_tracks_keeps_order_on_duplicates(self) -> None:
        first = make_track(filename="first.mp3")
        second = make_track(filename="second.mp3")
        track_list = TrackList(tracks=[])

        track_list.add_tracks(first, second, first)

        assert list(track_list) == [first, second, first]

    def test_extend_preserves_playlist_repetitions(self) -> None:
        first = make_track(filename="first.mp3")
        second = make_track(filename="second.mp3")
        track_list = TrackList(tracks=[first])

        track_list.extend([second, first])

        assert list(track_list) == [first, second, first]

    def test_remove_drops_the_track(self) -> None:
        first = make_track(filename="first.mp3")
        second = make_track(filename="second.mp3")
        track_list = TrackList(tracks=[first, second])

        track_list.remove(first)

        assert list(track_list) == [second]

    def test_remove_missing_track_raises(self) -> None:
        track_list = TrackList(tracks=[make_track(filename="first.mp3")])

        with pytest.raises(TrackNotInListError):
            track_list.remove(make_track(filename="unknown.mp3"))

    def test_len_and_contains(self) -> None:
        track = make_track()
        track_list = TrackList(tracks=[track])

        assert len(track_list) == 1
        assert track in track_list
        assert make_track(filename="other.mp3") not in track_list

    def test_mutates_the_backing_list_in_place(self) -> None:
        backing: list[Track] = []
        track_list = TrackList(tracks=backing)

        track_list.add_tracks(make_track())

        assert backing == list(track_list)
