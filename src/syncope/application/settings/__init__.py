"""Application-facing settings contracts."""

from syncope.application.settings.enums import (
    MASTER_BIDIRECTIONAL,
    DuplicateMode,
    MissingEntriesMode,
    MissingPlaylistsMode,
    PlaylistMatchKind,
    PlaylistPairSource,
    ScopePolicy,
)
from syncope.application.settings.pairs import (
    DirectoryPair,
    DirectoryPairs,
    PlaylistPair,
    PlaylistPairs,
    PlaylistRef,
    infer_device_kind,
    playlist_pair_digest,
    playlist_pair_payload,
)
from syncope.application.settings.policies import (
    DeletionPlanningSettings,
    DeletionPlaylistsPolicy,
    DeletionPolicy,
    FullSyncSettings,
    MatchingSettings,
    PlaylistSyncSettings,
)

__all__ = [
    "MASTER_BIDIRECTIONAL",
    "DeletionPlanningSettings",
    "DeletionPlaylistsPolicy",
    "DeletionPolicy",
    "DirectoryPair",
    "DirectoryPairs",
    "DuplicateMode",
    "FullSyncSettings",
    "MatchingSettings",
    "MissingEntriesMode",
    "MissingPlaylistsMode",
    "PlaylistMatchKind",
    "PlaylistPair",
    "PlaylistPairSource",
    "PlaylistPairs",
    "PlaylistRef",
    "PlaylistSyncSettings",
    "ScopePolicy",
    "infer_device_kind",
    "playlist_pair_digest",
    "playlist_pair_payload",
]
