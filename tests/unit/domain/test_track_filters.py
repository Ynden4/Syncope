"""Unit tests for track query filters and directives (ADR-0018, ADR-0019)."""

import dataclasses

import pytest

from factories.paths import make_canonical, make_location, make_relative
from syncope.domain.playlists.models import PlaylistId
from syncope.domain.sorting import SortOrder
from syncope.domain.tracks.errors import InvalidTrackFilterError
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
    TrackFilter,
    TrackInPlaylistFilter,
    TrackSortField,
    YearTrackFilter,
)
from syncope.domain.tracks.models import TrackFormat


class TestDurationTrackFilter:
    """Duration filters accept only a positive number of seconds."""

    def test_positive_duration_is_accepted(self) -> None:
        assert DurationTrackFilter(duration=1).duration == 1

    @pytest.mark.parametrize("duration", [0, -1, -180])
    def test_non_positive_duration_is_rejected(self, duration: int) -> None:
        with pytest.raises(InvalidTrackFilterError):
            DurationTrackFilter(duration=duration)


class TestTagTrackFilter:
    """Tag filters require at least one tag field."""

    def test_no_tags_is_rejected(self) -> None:
        with pytest.raises(InvalidTrackFilterError):
            TagTrackFilter()

    @pytest.mark.parametrize(
        "kwargs",
        [{"artist": "Artist"}, {"title": "Title"}, {"album": "Album"}, {"artist": "Artist", "title": "Title"}],
    )
    def test_at_least_one_tag_is_accepted(self, kwargs: dict[str, str]) -> None:
        assert isinstance(TagTrackFilter(**kwargs), TagTrackFilter)

    def test_partially_filled_tags_keep_other_fields_empty(self) -> None:
        tag_filter = TagTrackFilter(artist="Artist")

        assert tag_filter.title is None
        assert tag_filter.album is None


class TestYearTrackFilter:
    """Year filters accept only a positive year."""

    def test_positive_year_is_accepted(self) -> None:
        assert YearTrackFilter(year=1999).year == 1999

    @pytest.mark.parametrize("year", [0, -1])
    def test_non_positive_year_is_rejected(self, year: int) -> None:
        with pytest.raises(InvalidTrackFilterError):
            YearTrackFilter(year=year)


class TestLimitTrackFilter:
    """Limit directives must be positive."""

    def test_positive_limit_is_accepted(self) -> None:
        assert LimitTrackFilter(limit=10).limit == 10

    @pytest.mark.parametrize("limit", [0, -10])
    def test_non_positive_limit_is_rejected(self, limit: int) -> None:
        with pytest.raises(InvalidTrackFilterError):
            LimitTrackFilter(limit=limit)


class TestRegexTrackFilter:
    """Regex filters need a non-empty pattern and an explicit target."""

    @pytest.mark.parametrize("pattern", ["", None])
    def test_empty_pattern_is_rejected(self, pattern: str | None) -> None:
        with pytest.raises(InvalidTrackFilterError):
            RegexTrackFilter(pattern=pattern, target=RegexTarget.FILENAME)

    def test_pattern_and_target_are_kept(self) -> None:
        regex_filter = RegexTrackFilter(pattern=r"^A.*", target=RegexTarget.ARTIST)

        assert regex_filter.pattern == r"^A.*"
        assert regex_filter.target is RegexTarget.ARTIST

    @pytest.mark.parametrize(
        ("target", "expected"),
        [
            (RegexTarget.FILENAME, "filename"),
            (RegexTarget.RAW_PATH, "raw_path"),
            (RegexTarget.ARTIST, "artist"),
            (RegexTarget.TITLE, "title"),
            (RegexTarget.ALBUM, "album"),
        ],
    )
    def test_regex_targets(self, target: RegexTarget, expected: str) -> None:
        assert target.value == expected


class TestLocationAndFormatFilters:
    """Location, format and playlist-membership filters only carry their criteria."""

    def test_device_location_filter_keeps_location(self) -> None:
        location = make_location()

        assert DeviceTrackLocationFilter(path=location).path == location

    def test_relative_location_filter_keeps_path(self) -> None:
        path = make_relative("Artist/song.mp3")

        assert RelativeTrackLocationFilter(path=path).path == path

    def test_canonical_location_filter_keeps_path(self) -> None:
        canonical = make_canonical("music", "Artist/song.mp3")

        assert CanonicalTrackLocationFilter(path=canonical).path == canonical

    def test_format_filter_keeps_format(self) -> None:
        assert FormatTrackFilter(format=TrackFormat.FLAC).format is TrackFormat.FLAC

    def test_filename_filter_keeps_name(self) -> None:
        assert FilenameTrackFilter(name="song.mp3").name == "song.mp3"

    def test_playlist_membership_filter_keeps_identity_tuple(self) -> None:
        first, second = PlaylistId("one"), PlaylistId("two")

        membership = TrackInPlaylistFilter(playlist_ids=[first, second])

        assert membership.playlist_ids == (first, second)
        assert isinstance(membership.playlist_ids, tuple)

    def test_playlist_membership_requires_stable_ids(self) -> None:
        with pytest.raises(InvalidTrackFilterError):
            TrackInPlaylistFilter(playlist_ids=())
        with pytest.raises(InvalidTrackFilterError):
            TrackInPlaylistFilter(playlist_ids=("Rock",))  # type: ignore[arg-type]
        with pytest.raises(InvalidTrackFilterError):
            TrackInPlaylistFilter(playlist_ids=(PlaylistId("one"), PlaylistId("one")))

    def test_same_name_playlists_are_not_merged_by_identity(self) -> None:
        first, second = PlaylistId("one"), PlaylistId("two")

        assert TrackInPlaylistFilter(playlist_ids=(first,)) != TrackInPlaylistFilter(playlist_ids=(second,))


class TestFilterContract:
    """All track criteria share the `TrackFilter` marker, are frozen and compare by value."""

    @pytest.mark.parametrize(
        "track_filter",
        [
            DurationTrackFilter(duration=180),
            FilenameTrackFilter(name="song.mp3"),
            TagTrackFilter(artist="Artist"),
            YearTrackFilter(year=2020),
            DeviceTrackLocationFilter(path=make_location()),
            RelativeTrackLocationFilter(path=make_relative()),
            CanonicalTrackLocationFilter(path=make_canonical()),
            LimitTrackFilter(limit=10),
            FormatTrackFilter(format=TrackFormat.MP3),
            RegexTrackFilter(pattern="song", target=RegexTarget.FILENAME),
            TrackInPlaylistFilter(playlist_ids=(PlaylistId("one"),)),
            SortTracksFilter(field=TrackSortField.FILENAME),
        ],
    )
    def test_is_a_track_filter(self, track_filter: TrackFilter) -> None:
        assert isinstance(track_filter, TrackFilter)

    def test_equivalent_filters_are_equal(self) -> None:
        assert DurationTrackFilter(duration=180) == DurationTrackFilter(duration=180)
        assert DurationTrackFilter(duration=180) != DurationTrackFilter(duration=181)

    def test_filters_are_frozen(self) -> None:
        track_filter = DurationTrackFilter(duration=180)

        with pytest.raises(dataclasses.FrozenInstanceError):
            track_filter.duration = 200


class TestSortTracksFilter:
    """Sort directives default to ascending order and name their field."""

    def test_default_order_is_ascending(self) -> None:
        sort_filter = SortTracksFilter(field=TrackSortField.ARTIST)

        assert sort_filter.order is SortOrder.ASCENDING

    def test_explicit_order_is_kept(self) -> None:
        sort_filter = SortTracksFilter(field=TrackSortField.DURATION, order=SortOrder.DESCENDING)

        assert sort_filter.order is SortOrder.DESCENDING

    @pytest.mark.parametrize(
        ("field", "expected"),
        [
            (TrackSortField.FILENAME, "filename"),
            (TrackSortField.DURATION, "duration"),
            (TrackSortField.ARTIST, "artist"),
            (TrackSortField.TITLE, "title"),
        ],
    )
    def test_sort_fields(self, field: TrackSortField, expected: str) -> None:
        assert field.value == expected
