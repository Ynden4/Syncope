"""Verified playlist read values and translation context."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from syncope.application.dto.devices import DeviceEntry
from syncope.application.evidence import HashingBudget
from syncope.application.matching.ports import MatchingOutcome, MatchingSideScope, MatchSide
from syncope.application.matching.service import MatchingService
from syncope.application.playlists.sync.discovery import MAX_VERIFIED_READ_BYTES
from syncope.application.playlists.sync.errors import DiscoveryLimitError, PlaylistSyncReadError
from syncope.application.playlists.sync.missing import MissingEntryReport
from syncope.application.playlists.sync.models import TrackOccurrence
from syncope.domain.devices.models import Device, non_track_roots, track_roots
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.sync.models import FileEvidence
from syncope.domain.tracks.models import HASH_ALGORITHM_VERSION, Track

_DIGEST_HEX = 64


def identity_scope(device: Device, side: MatchSide) -> MatchingSideScope:
    """Track-area identity scope used by discovery and translation."""
    return MatchingSideScope(
        device_id=device.device_id,
        kind=device.kind,
        side=side,
        roots=tuple(root.raw for root in track_roots(device)),
        denied=tuple(root.raw for root in non_track_roots(device)),
        excluded=tuple(root.raw for root in device.excluded),
    )


@dataclass(frozen=True, slots=True)
class PlaylistCopy:
    """One sealed current playlist copy with ordered resolved occurrences."""

    device: Device
    location: DeviceLocation
    evidence: FileEvidence
    occurrences: tuple[TrackOccurrence, ...]
    catalog_digests: tuple[str | None, ...]
    audio_facts: tuple[FileEvidence, ...]
    missing_reports: tuple[MissingEntryReport, ...] = ()
    missing_removed: tuple[MissingEntryReport, ...] = ()

    def __post_init__(self) -> None:
        if type(self.device) is not Device:
            raise PlaylistSyncReadError("a playlist copy requires a device descriptor")
        if type(self.location) is not DeviceLocation or self.location.device_id != self.device.device_id:
            raise PlaylistSyncReadError("a playlist copy requires its own device location")
        if type(self.evidence) is not FileEvidence or self.evidence.sha256 is None:
            raise PlaylistSyncReadError("a playlist copy requires sealed facts with a digest")
        object.__setattr__(self, "occurrences", tuple(self.occurrences))
        object.__setattr__(self, "catalog_digests", tuple(self.catalog_digests))
        object.__setattr__(self, "audio_facts", tuple(self.audio_facts))
        object.__setattr__(self, "missing_reports", tuple(self.missing_reports))
        object.__setattr__(self, "missing_removed", tuple(self.missing_removed))
        for report in (*self.missing_reports, *self.missing_removed):
            if type(report) is not MissingEntryReport:
                raise PlaylistSyncReadError("missing-entry reports must be MissingEntryReport values")
        if not (len(self.occurrences) == len(self.catalog_digests) == len(self.audio_facts)):
            raise PlaylistSyncReadError("playlist copy evidence must align with its occurrences")
        for occurrence in self.occurrences:
            if type(occurrence) is not TrackOccurrence:
                raise PlaylistSyncReadError("playlist copy occurrences must be TrackOccurrence values")
        for fact in self.audio_facts:
            if type(fact) is not FileEvidence:
                raise PlaylistSyncReadError("playlist copy audio facts must be FileEvidence values")
        for digest in self.catalog_digests:
            if digest is not None and not _is_digest(digest):
                raise PlaylistSyncReadError("catalog digest must be lowercase SHA-256 or None")

    @property
    def identities(self) -> frozenset[str]:
        return frozenset(digest for digest in self.catalog_digests if digest is not None)

    @property
    def identities_complete(self) -> bool:
        return all(digest is not None for digest in self.catalog_digests)


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and len(value) == _DIGEST_HEX and all(char in "0123456789abcdef" for char in value)


def _seconds(value: datetime) -> int:
    return int(value.timestamp())


def _verified_catalog_digest(track: Track, location: DeviceLocation, fact: FileEvidence) -> str | None:
    observation = next((item for item in track.observations if item.location == location), None)
    if observation is None:
        return None
    if observation.size != fact.size or _seconds(observation.modified_at) != _seconds(fact.modified_at):
        return None
    digest = observation.full_hash
    if digest is None:
        return None
    if (
        digest.algorithm != "sha256"
        or digest.version != HASH_ALGORITHM_VERSION
        or digest.prefix_bytes is not None
        or digest.hashed_bytes != fact.size
        or not _is_digest(digest.digest)
    ):
        return None
    return digest.digest


@dataclass(slots=True)
class PlaylistReadBudget:
    max_bytes: int = MAX_VERIFIED_READ_BYTES
    spent: int = 0

    def reserve(self, size: int) -> None:
        if type(size) is not int or size < 0:
            raise PlaylistSyncReadError("invalid playlist read size")
        if self.spent + size > self.max_bytes:
            raise DiscoveryLimitError(f"playlist discovery exceeded {self.max_bytes} verified read bytes")
        self.spent += size


class PlaylistTargetState(StrEnum):
    """Read-only observation of one planned playlist destination."""

    MISSING = "missing"
    OCCUPIED = "occupied"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class PlaylistTargetProbe:
    """A confirmed absence is distinct from an occupied or unknown path."""

    state: PlaylistTargetState
    fact: FileEvidence | None = None


@dataclass(slots=True)
class TranslationContext:
    """Per-run state shared by all cross-device translations."""

    source_entry: DeviceEntry
    destination_entry: DeviceEntry
    source_device: Device
    destination_device: Device
    source_transport: BaseDevice
    destination_transport: BaseDevice
    matching: MatchingService | None = None
    hashing: HashingBudget = field(default_factory=HashingBudget)
    matching_outcome: MatchingOutcome | None = None
