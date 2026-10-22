"""Query filters and directives for playlists: domain-level criteria translated to storage queries by the db layer."""

from dataclasses import dataclass
from enum import StrEnum

from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.errors import InvalidPlaylistFilterError
from syncope.domain.playlists.models import PlaylistFormat
from syncope.domain.query import validate_pattern
from syncope.domain.sorting import SortOrder
from syncope.domain.tracks.models import TrackId


class PlaylistFilter:
    """Base marker for playlist query filters and directives (plain name per ADR-0019)."""


@dataclass(frozen=True, slots=True)
class NamePlaylistFilter(PlaylistFilter):
    """Match playlists by exact name."""

    name: str

    def __post_init__(self) -> None:
        if not self.name:
            raise InvalidPlaylistFilterError("playlist name must not be empty")


@dataclass(frozen=True, slots=True)
class RegexPlaylistFilter(PlaylistFilter):
    """Match playlist names against a regex."""

    pattern: str

    def __post_init__(self) -> None:
        validate_pattern(self.pattern, InvalidPlaylistFilterError)


@dataclass(frozen=True, slots=True)
class FormatPlaylistFilter(PlaylistFilter):
    """Match playlists by file format."""

    format: PlaylistFormat


@dataclass(frozen=True, slots=True)
class TrackCountPlaylistFilter(PlaylistFilter):
    """Match playlists whose track count falls into a range."""

    min_tracks: int | None = None
    max_tracks: int | None = None

    def __post_init__(self) -> None:
        if self.min_tracks is None and self.max_tracks is None:
            raise InvalidPlaylistFilterError("track count filter requires at least one of min_tracks/max_tracks")
        if self.min_tracks is not None and self.min_tracks < 0:
            raise InvalidPlaylistFilterError(f"min_tracks must not be negative, got {self.min_tracks}")
        if self.max_tracks is not None and self.max_tracks < 0:
            raise InvalidPlaylistFilterError(f"max_tracks must not be negative, got {self.max_tracks}")
        if self.min_tracks is not None and self.max_tracks is not None and self.min_tracks > self.max_tracks:
            raise InvalidPlaylistFilterError("min_tracks must not exceed max_tracks")


@dataclass(frozen=True, slots=True)
class PlaylistLocationFilter(PlaylistFilter):
    """Match playlists stored at a concrete device location."""

    location: DeviceLocation


@dataclass(frozen=True, slots=True)
class PlaylistsContainingTrackFilter(PlaylistFilter):
    """Match playlists that contain the given track (used by the Omni-Delete purge, ADR-0011)."""

    track_id: TrackId


class PlaylistSortField(StrEnum):
    """Fields playlist queries can be sorted by."""

    NAME = "name"
    FILENAME = "filename"
    FORMAT = "format"
    TRACK_COUNT = "track_count"


@dataclass(frozen=True, slots=True)
class SortPlaylistsFilter(PlaylistFilter):
    """Sort directive for playlist queries; several directives apply in sequence."""

    field: PlaylistSortField
    order: SortOrder = SortOrder.ASCENDING


@dataclass(frozen=True, slots=True)
class PlaylistQuery:
    """AND predicates followed by ordered sorts; location is the tie-breaker."""

    filters: tuple[PlaylistFilter, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "filters", tuple(self.filters))
        supported = (
            NamePlaylistFilter,
            RegexPlaylistFilter,
            FormatPlaylistFilter,
            TrackCountPlaylistFilter,
            PlaylistLocationFilter,
            PlaylistsContainingTrackFilter,
            SortPlaylistsFilter,
        )
        if any(type(item) not in supported for item in self.filters):
            raise InvalidPlaylistFilterError("unsupported playlist filter")
        fields = [item.field for item in self.filters if isinstance(item, SortPlaylistsFilter)]
        if len(fields) != len(set(fields)):
            raise InvalidPlaylistFilterError("query must not sort the same field twice")
