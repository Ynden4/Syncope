"""Public facade for audio tracks: models, queries and repository port (ADR-0006, ADR-0019, ADR-0020).

Domain errors are intentionally not re-exported; import them from
`syncope.domain.tracks.errors`.
"""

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
    TrackQuery,
    TrackSortField,
    YearTrackFilter,
)
from syncope.domain.tracks.models import (
    Track,
    TrackDuration,
    TrackFormat,
    TrackId,
    TrackList,
    TrackMetaHash,
    TrackTags,
)
from syncope.domain.tracks.protocols import TrackRepositoryProtocol

__all__ = [
    "CanonicalTrackLocationFilter",
    "DeviceTrackLocationFilter",
    "DurationTrackFilter",
    "FilenameTrackFilter",
    "FormatTrackFilter",
    "LimitTrackFilter",
    "RegexTarget",
    "RegexTrackFilter",
    "RelativeTrackLocationFilter",
    "SortTracksFilter",
    "TagTrackFilter",
    "Track",
    "TrackDuration",
    "TrackFilter",
    "TrackFormat",
    "TrackId",
    "TrackInPlaylistFilter",
    "TrackList",
    "TrackMetaHash",
    "TrackQuery",
    "TrackRepositoryProtocol",
    "TrackSortField",
    "TrackTags",
    "YearTrackFilter",
]
