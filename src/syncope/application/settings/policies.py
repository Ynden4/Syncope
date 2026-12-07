"""Narrow immutable settings received by application services.

`syncope.config` remains the only owner of YAML/Pydantic schemas. Its
`converters` module adapts those schemas to these DTOs so application modules
never import configuration models.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from syncope.application.matching.ports import MatchingRuleSpec
from syncope.application.settings.enums import (
    DuplicateMode,
    MissingEntriesMode,
    MissingPlaylistsMode,
    ScopePolicy,
)
from syncope.domain.playlists.models import PlaylistFormat
from syncope.domain.tracks.models import TrackFormat


@dataclass(frozen=True, slots=True)
class DeletionPolicy:
    """Effective explicit-deletion configuration for one invocation."""

    matched_copies: Literal["off", "accepted", "sha256"]
    matching_min_score: float | None
    playlists_purge: bool
    playlists_unsupported: Literal["block", "preserve"]
    deprecated_alias: bool


@dataclass(frozen=True, slots=True)
class DeletionPlaylistsPolicy:
    """M3U8 purge policy used only by deletion operations."""

    purge: bool
    unsupported: Literal["block", "preserve"]


@dataclass(frozen=True, slots=True)
class DeletionPlanningSettings:
    """Deletion planning policy plus the matching acceptance threshold."""

    policy: DeletionPolicy
    matching_accept_score: float | None


@dataclass(frozen=True, slots=True)
class MatchingSettings:
    """Effective matching rules, threshold and canonical fingerprint payload."""

    rules: tuple[MatchingRuleSpec, ...]
    accept_score: float | None
    fingerprint_payload: Mapping[str, object]

    def __post_init__(self) -> None:
        object.__setattr__(self, "rules", tuple(self.rules))
        object.__setattr__(self, "fingerprint_payload", MappingProxyType(dict(self.fingerprint_payload)))


@dataclass(frozen=True, slots=True)
class PlaylistSyncSettings:
    """Playlist planning settings consumed outside the YAML schema."""

    devices_master: str
    playlist_format: PlaylistFormat
    playlist_extensions: frozenset[PlaylistFormat]
    audio_extensions: frozenset[TrackFormat]
    create_missing: bool
    duplicates: DuplicateMode
    missing_entries: MissingEntriesMode
    matching_fingerprint_payload: Mapping[str, object]

    def __post_init__(self) -> None:
        object.__setattr__(self, "playlist_extensions", frozenset(self.playlist_extensions))
        object.__setattr__(self, "audio_extensions", frozenset(self.audio_extensions))
        object.__setattr__(
            self,
            "matching_fingerprint_payload",
            MappingProxyType(dict(self.matching_fingerprint_payload)),
        )


@dataclass(frozen=True, slots=True)
class FullSyncSettings:
    """Full-sync policy plus the playlist deletion policy it seals."""

    scope_policy: ScopePolicy
    missing_entries: MissingEntriesMode
    missing_playlists: MissingPlaylistsMode
    playlists_create_missing: bool
    deletion_playlists: DeletionPlaylistsPolicy


__all__ = [
    "DeletionPlanningSettings",
    "DeletionPlaylistsPolicy",
    "DeletionPolicy",
    "FullSyncSettings",
    "MatchingSettings",
    "PlaylistSyncSettings",
]
