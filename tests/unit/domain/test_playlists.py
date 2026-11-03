"""Unit tests for playlist models and query filters (ADR-0007, ADR-0019)."""

import dataclasses

import pytest

from factories.paths import make_location, make_relative
from factories.tracks import make_track, make_track_list
from syncope.domain.playlists.errors import InvalidPlaylistFilterError, InvalidPlaylistIdError
from syncope.domain.playlists.filters import (
    FormatPlaylistFilter,
    NamePlaylistFilter,
    PlaylistFilter,
    PlaylistLocationFilter,
    PlaylistsContainingTrackFilter,
    PlaylistSortField,
    RegexPlaylistFilter,
    SortPlaylistsFilter,
    TrackCountPlaylistFilter,
)
from syncope.domain.playlists.models import Playlist, PlaylistFormat, PlaylistId
from syncope.domain.sorting import SortOrder
from syncope.domain.tracks.models import TrackList


def make_playlist(
    *,
    name: str = "Party 2026",
    filename: str = "party.m3u8",
    location: str = "pc",
    playlist_id: PlaylistId | None = None,
) -> Playlist:
    """Build a playlist copy; the identity is generated unless given."""
    return Playlist(
        name=name,
        filename=filename,
        tracks=make_track_list(make_track(filename="first.mp3")),
        relative_path=make_relative(f"{filename}"),
        location=make_location(device_id=location),
        format=PlaylistFormat.M3U8,
        playlist_id=PlaylistId() if playlist_id is None else playlist_id,
    )


class TestPlaylistId:
    """`PlaylistId` is an opaque persistent identity like `TrackId` (ADR-0020)."""

    def test_generates_unique_hex_values(self) -> None:
        first, second = PlaylistId(), PlaylistId()

        assert first != second
        assert len(first.value) == 32
        assert first.value == first.value.lower()
        assert all(character in "0123456789abcdef" for character in first.value)

    def test_restores_a_persisted_value(self) -> None:
        assert PlaylistId("persisted").value == "persisted"

    @pytest.mark.parametrize("value", ["", "   "])
    def test_empty_value_is_rejected(self, value: str) -> None:
        with pytest.raises(InvalidPlaylistIdError):
            PlaylistId(value)

    def test_is_frozen(self) -> None:
        playlist_id = PlaylistId()

        with pytest.raises(dataclasses.FrozenInstanceError):
            playlist_id.value = "other"


class TestPlaylistIdentity:
    """A playlist compares by its stable identity, not by mutable fields."""

    def test_same_identity_with_different_fields_is_equal(self) -> None:
        playlist_id = PlaylistId()

        first = make_playlist(name="First", location="pc", playlist_id=playlist_id)
        second = make_playlist(name="Second", location="phone", playlist_id=playlist_id)

        assert first == second

    def test_different_identities_are_not_equal(self) -> None:
        first = make_playlist(playlist_id=PlaylistId("one"))
        second = make_playlist(playlist_id=PlaylistId("two"))

        assert first != second

    def test_identity_cannot_be_reassigned(self) -> None:
        playlist = make_playlist()

        with pytest.raises(AttributeError):
            playlist.playlist_id = PlaylistId()

    def test_replace_keeps_identity(self) -> None:
        playlist = make_playlist()

        renamed = dataclasses.replace(playlist, name="New")

        assert renamed.playlist_id == playlist.playlist_id
        assert renamed == playlist


class TestPlaylistModel:
    """A playlist copy lives on one device; file name and inner title are independent."""

    def test_playlist_keeps_its_parts(self) -> None:
        track_list = make_track_list(make_track(filename="first.mp3"))
        location = make_location()
        relative = make_relative("Rock/party.m3u8")

        playlist = Playlist(
            name="Party 2026",
            filename="party.m3u8",
            tracks=track_list,
            relative_path=relative,
            location=location,
            format=PlaylistFormat.M3U8,
        )

        assert playlist.name == "Party 2026"
        assert playlist.filename == "party.m3u8"
        assert playlist.tracks is track_list
        assert playlist.relative_path == relative
        assert playlist.location == location
        assert playlist.format is PlaylistFormat.M3U8

    def test_tracks_are_mutable_through_the_list(self) -> None:
        playlist = Playlist(
            name="Empty",
            filename="empty.m3u8",
            tracks=TrackList(tracks=[]),
            relative_path=make_relative("empty.m3u8"),
            location=make_location(),
            format=PlaylistFormat.M3U8,
        )

        playlist.tracks.add_tracks(make_track())

        assert len(playlist.tracks) == 1

    @pytest.mark.parametrize(
        ("playlist_format", "expected"),
        [
            (PlaylistFormat.M3U8, "m3u8"),
            (PlaylistFormat.M3U, "m3u"),
            (PlaylistFormat.PLS, "pls"),
            (PlaylistFormat.XSPF, "xspf"),
            (PlaylistFormat.WPL, "wpl"),
            (PlaylistFormat.AIMPPL, "aimppl"),
            (PlaylistFormat.FPL, "fpl"),
        ],
    )
    def test_playlist_formats(self, playlist_format: PlaylistFormat, expected: str) -> None:
        assert playlist_format.value == expected


class TestNameAndRegexPlaylistFilters:
    """Name and regex criteria must not be empty."""

    def test_name_filter_keeps_name(self) -> None:
        assert NamePlaylistFilter(name="Rock").name == "Rock"

    @pytest.mark.parametrize("name", ["", None])
    def test_empty_name_is_rejected(self, name: str | None) -> None:
        with pytest.raises(InvalidPlaylistFilterError):
            NamePlaylistFilter(name=name)

    def test_regex_filter_keeps_pattern(self) -> None:
        assert RegexPlaylistFilter(pattern=r"^Rock").pattern == r"^Rock"

    @pytest.mark.parametrize("pattern", ["", None])
    def test_empty_regex_is_rejected(self, pattern: str | None) -> None:
        with pytest.raises(InvalidPlaylistFilterError):
            RegexPlaylistFilter(pattern=pattern)


class TestTrackCountPlaylistFilter:
    """Track-count ranges must be non-negative and consistent."""

    def test_range_is_kept(self) -> None:
        track_count = TrackCountPlaylistFilter(min_tracks=1, max_tracks=10)

        assert track_count.min_tracks == 1
        assert track_count.max_tracks == 10

    def test_no_bounds_is_rejected(self) -> None:
        with pytest.raises(InvalidPlaylistFilterError):
            TrackCountPlaylistFilter()

    @pytest.mark.parametrize("min_tracks", [-1, -10])
    def test_negative_minimum_is_rejected(self, min_tracks: int) -> None:
        with pytest.raises(InvalidPlaylistFilterError):
            TrackCountPlaylistFilter(min_tracks=min_tracks)

    @pytest.mark.parametrize("max_tracks", [-1, -10])
    def test_negative_maximum_is_rejected(self, max_tracks: int) -> None:
        with pytest.raises(InvalidPlaylistFilterError):
            TrackCountPlaylistFilter(max_tracks=max_tracks)

    def test_minimum_above_maximum_is_rejected(self) -> None:
        with pytest.raises(InvalidPlaylistFilterError):
            TrackCountPlaylistFilter(min_tracks=11, max_tracks=10)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"min_tracks": 5, "max_tracks": 5},
            {"min_tracks": 0, "max_tracks": 0},
            {"min_tracks": 0},
            {"max_tracks": 0},
        ],
    )
    def test_valid_bounds_are_accepted(self, kwargs: dict[str, int]) -> None:
        assert isinstance(TrackCountPlaylistFilter(**kwargs), TrackCountPlaylistFilter)


class TestPlaylistFilterContract:
    """Filters share the `PlaylistFilter` marker and are frozen values."""

    @pytest.mark.parametrize(
        "playlist_filter",
        [
            NamePlaylistFilter(name="Rock"),
            RegexPlaylistFilter(pattern="Rock"),
            FormatPlaylistFilter(format=PlaylistFormat.M3U8),
            TrackCountPlaylistFilter(min_tracks=1),
            PlaylistLocationFilter(location=make_location()),
            PlaylistsContainingTrackFilter(track_id=make_track().track_id),
            SortPlaylistsFilter(field=PlaylistSortField.NAME),
        ],
    )
    def test_is_a_playlist_filter(self, playlist_filter: PlaylistFilter) -> None:
        assert isinstance(playlist_filter, PlaylistFilter)

    def test_filters_are_frozen(self) -> None:
        playlist_filter = NamePlaylistFilter(name="Rock")

        with pytest.raises(dataclasses.FrozenInstanceError):
            playlist_filter.name = "Jazz"

    def test_filters_compare_by_value(self) -> None:
        assert NamePlaylistFilter(name="Rock") == NamePlaylistFilter(name="Rock")
        assert NamePlaylistFilter(name="Rock") != NamePlaylistFilter(name="Jazz")


class TestPlaylistSorting:
    """Sort directives default to ascending order."""

    @pytest.mark.parametrize(
        ("field", "expected"),
        [
            (PlaylistSortField.NAME, "name"),
            (PlaylistSortField.FILENAME, "filename"),
            (PlaylistSortField.FORMAT, "format"),
            (PlaylistSortField.TRACK_COUNT, "track_count"),
        ],
    )
    def test_sort_fields(self, field: PlaylistSortField, expected: str) -> None:
        assert field.value == expected

    def test_default_order_is_ascending(self) -> None:
        assert SortPlaylistsFilter(field=PlaylistSortField.NAME).order is SortOrder.ASCENDING

    def test_explicit_order_is_kept(self) -> None:
        sort_filter = SortPlaylistsFilter(field=PlaylistSortField.TRACK_COUNT, order=SortOrder.DESCENDING)

        assert sort_filter.order is SortOrder.DESCENDING
