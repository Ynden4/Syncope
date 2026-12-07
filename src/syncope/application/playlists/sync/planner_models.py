"""Frozen playlist planning models and the static pair snapshot store."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from syncope.application.dto.devices import DeviceEntry
from syncope.application.errors import InvalidRequestError
from syncope.application.playlists.sync.models import DuplicateMode, Issue, PairMode
from syncope.application.settings.enums import MissingEntriesMode
from syncope.application.settings.pairs import PlaylistPair, PlaylistPairs, PlaylistRef
from syncope.domain.devices.models import DeviceId

PLANNING_ALGORITHM_VERSION = 2


@dataclass(frozen=True, slots=True)
class FrozenPlaylistPair:
    """One selected pair with frozen mode, refs and prepare-time issues."""

    pair_id: str
    mode: PairMode
    leader_device_id: DeviceId | None
    left_ref: PlaylistRef | None
    right_ref: PlaylistRef | None
    left_duplicates: DuplicateMode
    right_duplicates: DuplicateMode
    issues: tuple[Issue, ...] = ()
    source_config: PlaylistPair | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.pair_id, str) or not self.pair_id.strip():
            raise InvalidRequestError("playlist pair id must be a non-empty string")
        if self.mode not in ("master", "bidirectional"):
            raise InvalidRequestError("playlist pair mode is unknown")
        if self.mode == "master" and self.leader_device_id is None:
            raise InvalidRequestError("a master playlist pair requires a leader device")
        if self.mode == "bidirectional" and self.leader_device_id is not None:
            raise InvalidRequestError("a bidirectional playlist pair has no leader device")
        object.__setattr__(self, "issues", tuple(self.issues))


@dataclass(frozen=True, slots=True)
class PlaylistSyncPreparation:
    """Validated request and immutable plan scope, before any device I/O."""

    left_entry: DeviceEntry
    right_entry: DeviceEntry
    pairs: tuple[FrozenPlaylistPair, ...]
    requested_pair_id: str | None
    config_fingerprint: str
    missing_entries_mode: MissingEntriesMode = MissingEntriesMode.OFF
    algorithm_version: int = PLANNING_ALGORITHM_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "pairs", tuple(self.pairs))
        if self.left_entry.device_id == self.right_entry.device_id:
            raise InvalidRequestError("a playlist plan requires two different devices")
        if not isinstance(self.missing_entries_mode, MissingEntriesMode):
            raise InvalidRequestError("a playlist plan requires a missing-entry mode")
        if self.requested_pair_id is not None and self.requested_pair_id not in {pair.pair_id for pair in self.pairs}:
            raise InvalidRequestError("requested playlist pair is absent from the scope")


class _StaticPairStore:
    """Minimal store view for a caller that supplied a frozen pair snapshot."""

    def __init__(self, snapshot: PlaylistPairs) -> None:
        self._snapshot = snapshot

    async def load_or_empty(self) -> PlaylistPairs:
        return self._snapshot

    async def merge_auto(
        self,
        detected: Sequence[PlaylistPair],
        *,
        complete: bool = True,
    ) -> PlaylistPairs:
        del detected, complete
        raise InvalidRequestError("a static pair snapshot cannot be saved")
