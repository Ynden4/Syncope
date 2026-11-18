"""Public facade for audio tracks: models, queries and repository port (ADR-0006, ADR-0019, ADR-0020).

Domain errors are intentionally not re-exported; import them from
`syncope.domain.tracks.errors`.
"""

from syncope.domain.tracks.filters import (
    AfterTrackIdFilter,
    CanonicalTrackLocationFilter,
    DeviceTrackFilter,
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
    TextTrackFilter,
    TrackFilter,
    TrackIdFilter,
    TrackInPlaylistFilter,
    TrackQuery,
    TrackSortField,
    YearTrackFilter,
)
from syncope.domain.tracks.models import (
    FileHash,
    Track,
    TrackDuration,
    TrackFormat,
    TrackId,
    TrackList,
    TrackLocationObservation,
    TrackMetaHash,
    TrackTags,
)
from syncope.domain.tracks.protocols import TrackRepositoryProtocol

__all__ = [
    "AfterTrackIdFilter",
    "CanonicalTrackLocationFilter",
    "DeviceTrackFilter",
    "DeviceTrackLocationFilter",
    "DurationTrackFilter",
    "FileHash",
    "FilenameTrackFilter",
    "FormatTrackFilter",
    "LimitTrackFilter",
    "RegexTarget",
    "RegexTrackFilter",
    "RelativeTrackLocationFilter",
    "SortTracksFilter",
    "TagTrackFilter",
    "TextTrackFilter",
    "Track",
    "TrackDuration",
    "TrackFilter",
    "TrackFormat",
    "TrackId",
    "TrackIdFilter",
    "TrackInPlaylistFilter",
    "TrackList",
    "TrackLocationObservation",
    "TrackMetaHash",
    "TrackQuery",
    "TrackRepositoryProtocol",
    "TrackSortField",
    "TrackTags",
    "YearTrackFilter",
]
