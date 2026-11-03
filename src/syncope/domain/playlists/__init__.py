"""Public facade for playlists: models, queries and repository port (ADR-0007, ADR-0019, ADR-0020).

Domain errors are intentionally not re-exported; import them from
`syncope.domain.playlists.errors`.
"""

from syncope.domain.playlists.filters import (
    FormatPlaylistFilter,
    NamePlaylistFilter,
    PlaylistFilter,
    PlaylistLocationFilter,
    PlaylistQuery,
    PlaylistsContainingTrackFilter,
    PlaylistSortField,
    RegexPlaylistFilter,
    SortPlaylistsFilter,
    TrackCountPlaylistFilter,
)
from syncope.domain.playlists.models import Playlist, PlaylistFormat, PlaylistId
from syncope.domain.playlists.protocols import PlaylistRepositoryProtocol

__all__ = [
    "FormatPlaylistFilter",
    "NamePlaylistFilter",
    "Playlist",
    "PlaylistFilter",
    "PlaylistFormat",
    "PlaylistId",
    "PlaylistLocationFilter",
    "PlaylistQuery",
    "PlaylistRepositoryProtocol",
    "PlaylistSortField",
    "PlaylistsContainingTrackFilter",
    "RegexPlaylistFilter",
    "SortPlaylistsFilter",
    "TrackCountPlaylistFilter",
]
