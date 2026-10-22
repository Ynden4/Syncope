"""Query filters and directives for tracks: domain-level criteria translated to storage queries by the db layer."""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from syncope.domain.paths.models import CanonicalPath, DeviceLocation, RelativePath
from syncope.domain.query import validate_pattern
from syncope.domain.sorting import SortOrder
from syncope.domain.tracks.errors import InvalidTrackFilterError
from syncope.domain.tracks.models import TrackFormat


class TrackFilter:
    """Base marker for track query filters and directives (plain name per ADR-0019)."""


@dataclass(frozen=True, slots=True)
class DurationTrackFilter(TrackFilter):
    """Match tracks by duration in whole seconds."""

    duration: int

    def __post_init__(self) -> None:
        if self.duration <= 0:
            raise InvalidTrackFilterError(f"duration filter must be positive, got {self.duration}")


@dataclass(frozen=True, slots=True)
class FilenameTrackFilter(TrackFilter):
    """Match tracks by file name."""

    name: str

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise InvalidTrackFilterError("filename must not be empty")


@dataclass(frozen=True, slots=True)
class TagTrackFilter(TrackFilter):
    """Match tracks by tags; at least one field must be set."""

    artist: str | None = None
    title: str | None = None
    album: str | None = None

    def __post_init__(self) -> None:
        if self.artist is None and self.title is None and self.album is None:
            raise InvalidTrackFilterError("tag filter requires at least one of artist/title/album")


@dataclass(frozen=True, slots=True)
class YearTrackFilter(TrackFilter):
    """Match tracks by release year."""

    year: int

    def __post_init__(self) -> None:
        if self.year <= 0:
            raise InvalidTrackFilterError(f"year filter must be positive, got {self.year}")


@dataclass(frozen=True, slots=True)
class DeviceTrackLocationFilter(TrackFilter):
    """Match tracks present at a concrete device location."""

    path: DeviceLocation


@dataclass(frozen=True, slots=True)
class RelativeTrackLocationFilter(TrackFilter):
    """Match tracks by a slot-relative path."""

    path: RelativePath


@dataclass(frozen=True, slots=True)
class CanonicalTrackLocationFilter(TrackFilter):
    """Match tracks by a canonical (slot, path) identity."""

    path: CanonicalPath


@dataclass(frozen=True, slots=True)
class LimitTrackFilter(TrackFilter):
    """Cap the number of returned tracks."""

    limit: int

    def __post_init__(self) -> None:
        if self.limit <= 0:
            raise InvalidTrackFilterError(f"limit must be positive, got {self.limit}")


@dataclass(frozen=True, slots=True)
class FormatTrackFilter(TrackFilter):
    """Match tracks by audio format."""

    format: TrackFormat


class RegexTarget(StrEnum):
    """Part of a track record a regex filter applies to."""

    FILENAME = "filename"
    RAW_PATH = "raw_path"
    ARTIST = "artist"
    TITLE = "title"
    ALBUM = "album"


@dataclass(frozen=True, slots=True)
class RegexTrackFilter(TrackFilter):
    """Match a regex against one chosen part of a track record."""

    pattern: str
    target: RegexTarget

    def __post_init__(self) -> None:
        validate_pattern(self.pattern, InvalidTrackFilterError)


@dataclass(frozen=True, slots=True)
class TrackInPlaylistFilter(TrackFilter):
    """Match tracks that belong to the given playlists (joined by playlist name)."""

    playlist_names: Sequence[str]

    def __post_init__(self) -> None:
        if isinstance(self.playlist_names, str) or not self.playlist_names:
            raise InvalidTrackFilterError("playlist names must be a non-empty sequence")
        if any(not name.strip() for name in self.playlist_names):
            raise InvalidTrackFilterError("playlist names must not be empty")
        object.__setattr__(self, "playlist_names", tuple(self.playlist_names))


class TrackSortField(StrEnum):
    """Fields track queries can be sorted by."""

    FILENAME = "filename"
    DURATION = "duration"
    ARTIST = "artist"
    TITLE = "title"


@dataclass(frozen=True, slots=True)
class SortTracksFilter(TrackFilter):
    """Sort directive for track queries; several directives apply in sequence."""

    field: TrackSortField
    order: SortOrder = SortOrder.ASCENDING


@dataclass(frozen=True, slots=True)
class TrackQuery:
    """AND predicates, ordered sorting, then one limit; unknown types are errors.

    Equal sort keys must be ordered by stable TrackId. Deleted tracks are
    excluded unless include_deleted is explicitly enabled.
    """

    filters: tuple[TrackFilter, ...] = ()
    include_deleted: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "filters", tuple(self.filters))
        supported = (
            DurationTrackFilter,
            FilenameTrackFilter,
            TagTrackFilter,
            YearTrackFilter,
            DeviceTrackLocationFilter,
            RelativeTrackLocationFilter,
            CanonicalTrackLocationFilter,
            LimitTrackFilter,
            FormatTrackFilter,
            RegexTrackFilter,
            TrackInPlaylistFilter,
            SortTracksFilter,
        )
        if any(type(item) not in supported for item in self.filters):
            raise InvalidTrackFilterError("unsupported track filter")
        if sum(isinstance(item, LimitTrackFilter) for item in self.filters) > 1:
            raise InvalidTrackFilterError("query may contain only one limit")
        fields = [item.field for item in self.filters if isinstance(item, SortTracksFilter)]
        if len(fields) != len(set(fields)):
            raise InvalidTrackFilterError("query must not sort the same field twice")
