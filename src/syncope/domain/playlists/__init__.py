"""Public facade for playlists: models, queries, parsing and repository port.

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
from syncope.domain.playlists.m3u8 import M3U8Entry, parse_m3u8
from syncope.domain.playlists.models import (
    Playlist,
    PlaylistDiagnosticKind,
    PlaylistFormat,
    PlaylistId,
)
from syncope.domain.playlists.paths import resolve_playlist_entry
from syncope.domain.playlists.protocols import PlaylistRepositoryProtocol

__all__ = [
    "FormatPlaylistFilter",
    "M3U8Entry",
    "NamePlaylistFilter",
    "Playlist",
    "PlaylistDiagnosticKind",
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
    "parse_m3u8",
    "resolve_playlist_entry",
]
