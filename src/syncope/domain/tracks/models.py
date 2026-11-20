"""Domain models for audio tracks (ADR-0006)."""

import hashlib
import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Self
from uuid import uuid4

from syncope.domain.paths.models import DeviceLocation
from syncope.domain.tracks.errors import (
    InvalidTrackDurationError,
    InvalidTrackIdError,
    InvalidTrackObservationError,
    TrackNotInListError,
)


class TrackFormat(StrEnum):
    """Audio format identifier without a leading dot (e.g. `mp3`)."""

    MP3 = "mp3"
    FLAC = "flac"
    OPUS = "opus"
    AAC = "aac"
    OGG = "ogg"
    OGA = "oga"
    WAV = "wav"
    AIFF = "aiff"
    DSD = "dsd"
    ALAC = "alac"
    APE = "ape"
    M4A = "m4a"
    M4B = "m4b"
    M4R = "m4r"


RAW_TAGS_MAX_COUNT = 64
RAW_TAGS_MAX_VALUES = 16
RAW_TAGS_MAX_VALUE_CHARS = 512
RAW_TAGS_MAX_JSON_BYTES = 16 * 1024


@dataclass(frozen=True, slots=True)
class TrackTags:
    """The single current container of editable audio tags (ADR-0006).

    A large split of bitrate/format and a separate content-hash subsystem are
    deliberately out of scope for this stage. Technical file data stays on
    `Track`; size and modification time never authenticate content.

    `raw_tags` preserves textual raw container tags for the lenient catalog tag
    mode (ADR-0028). It is bounded, does not participate in `meta_hash`, search
    or `TrackId`, and is empty outside that mode.
    """

    artist: str | None = None
    title: str | None = None
    album: str | None = None
    album_artist: str | None = None
    year: int | None = None
    track_number: int | None = None
    disc_number: int | None = None
    bitrate: int | None = None
    format: TrackFormat | None = None
    raw_tags: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def __post_init__(self) -> None:
        normalized: list[tuple[str, tuple[str, ...]]] = []
        seen: set[str] = set()
        for item in self.raw_tags:
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                raise InvalidTrackObservationError("raw tags must be (key, values) pairs")
            key, values = item
            if not isinstance(key, str) or not key:
                raise InvalidTrackObservationError("raw tag keys must be non-empty strings")
            if key in seen:
                raise InvalidTrackObservationError(f"duplicate raw tag key: {key!r}")
            if not isinstance(values, (tuple, list)):
                raise InvalidTrackObservationError("raw tag values must be a sequence of strings")
            cleaned: list[str] = []
            for value in values:
                if not isinstance(value, str):
                    raise InvalidTrackObservationError("raw tag values must be strings")
                if len(value) > RAW_TAGS_MAX_VALUE_CHARS:
                    raise InvalidTrackObservationError("raw tag value exceeds the character limit")
                cleaned.append(value)
            if len(cleaned) > RAW_TAGS_MAX_VALUES:
                raise InvalidTrackObservationError("raw tag has too many values")
            seen.add(key)
            normalized.append((key, tuple(cleaned)))
        if len(normalized) > RAW_TAGS_MAX_COUNT:
            raise InvalidTrackObservationError("too many raw tags")
        payload = json.dumps({key: list(values) for key, values in normalized}, ensure_ascii=False)
        if len(payload.encode("utf-8")) > RAW_TAGS_MAX_JSON_BYTES:
            raise InvalidTrackObservationError("raw tags exceed the JSON size limit")
        object.__setattr__(self, "raw_tags", tuple(normalized))


def _normalize_meta(value: str | None) -> str:
    """Minimal meta normalization: casefold plus whitespace collapsing (ADR-0006)."""
    return " ".join((value or "").casefold().split())


@dataclass(frozen=True, slots=True)
class TrackId:
    """Opaque persistent identity; unrelated to editable metadata (ADR-0020)."""

    value: str = field(default_factory=lambda: uuid4().hex)

    def __post_init__(self) -> None:
        if not self.value.strip():
            raise InvalidTrackIdError("track id must not be empty")


@dataclass(frozen=True, slots=True)
class TrackMetaHash:
    """Non-unique candidate lookup key, never a primary key."""

    value: str

    @classmethod
    def from_meta(cls, artist: str | None, title: str | None, duration: "TrackDuration") -> Self:
        """Build the meta-hash from artist, title and duration."""
        payload = json.dumps([_normalize_meta(artist), _normalize_meta(title), duration.value], ensure_ascii=False)
        return cls(value=hashlib.sha256(payload.encode("utf-8")).hexdigest())


@dataclass(slots=True, frozen=True)
class TrackDuration:
    """Duration of a track in whole seconds."""

    value: int

    def __post_init__(self) -> None:
        if type(self.value) is not int or self.value <= 0:
            raise InvalidTrackDurationError(f"track duration must be positive, got {self.value}")

    def get_duration_text(self) -> str:
        """Human-readable duration: `H:MM:SS` when hours are present, otherwise `M:SS`."""
        hours, rest = divmod(self.value, 3600)
        minutes, seconds = divmod(rest, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes}:{seconds:02d}"


HASH_ALGORITHM_VERSION = 1


@dataclass(frozen=True, slots=True)
class FileHash:
    """One deterministic content digest with the exact amount of data it covers.

    The configured prefix and the actually hashed byte count are stored next to
    the digest: results produced under different hashing policies are never
    silently comparable (ADR-0027).
    """

    digest: str
    hashed_bytes: int
    prefix_bytes: int | None = None
    algorithm: str = "sha256"
    version: int = HASH_ALGORITHM_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.algorithm, str) or not self.algorithm.strip():
            raise InvalidTrackObservationError("hash algorithm must not be empty")
        if type(self.version) is not int or self.version < 1:
            raise InvalidTrackObservationError("hash version must be a positive integer")
        if not isinstance(self.digest, str) or not self.digest or any(char.isspace() for char in self.digest):
            raise InvalidTrackObservationError("hash digest must be a non-empty string without whitespace")
        if type(self.hashed_bytes) is not int or self.hashed_bytes < 0:
            raise InvalidTrackObservationError("hashed byte count must be a non-negative integer")
        if self.prefix_bytes is not None:
            if type(self.prefix_bytes) is not int or self.prefix_bytes < 0:
                raise InvalidTrackObservationError("prefix byte count must be a non-negative integer or None")
            if self.hashed_bytes > self.prefix_bytes:
                raise InvalidTrackObservationError("hashed bytes cannot exceed the configured prefix")


@dataclass(frozen=True, slots=True)
class TrackLocationObservation:
    """Last successful file observation of one physical location.

    Size, modification time and hashes belong to the location, not to the
    track: copies of the same content on different devices may differ. The
    timestamp is the observation time, not a promise that the file is online.
    """

    location: DeviceLocation
    size: int
    modified_at: datetime
    last_observed_at: datetime
    source_task_id: str
    fast_hash: FileHash | None = None
    full_hash: FileHash | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.location, DeviceLocation):
            raise InvalidTrackObservationError("location observation requires a DeviceLocation")
        if type(self.size) is not int or self.size < 0:
            raise InvalidTrackObservationError("observed size must be a non-negative integer")
        for name, value in (("modified_at", self.modified_at), ("last_observed_at", self.last_observed_at)):
            if not isinstance(value, datetime) or value.utcoffset() is None:
                raise InvalidTrackObservationError(f"{name} must be a timezone-aware datetime")
        if not isinstance(self.source_task_id, str) or not self.source_task_id.strip():
            raise InvalidTrackObservationError("source task id must be a non-empty string")
        for name, hash_value in (("fast_hash", self.fast_hash), ("full_hash", self.full_hash)):
            if hash_value is not None and not isinstance(hash_value, FileHash):
                raise InvalidTrackObservationError(f"{name} must be a FileHash or None")


@dataclass(slots=True, eq=False)
class Track:
    """One file-based audio track version: tags, technical data and presence.

    A track is a file version, not a logical recording: FLAC and MP3 copies are
    different `Track` entities with different `TrackId` values. Matching returns
    candidates and never merges identities or moves candidates into
    `locations` automatically. `TrackId` does not change when an existing entity
    is edited; the policy for creating a new version on external changes
    belongs to the future catalog application.

    `tags` is the single source of metadata; `filename` is the primary file name
    of this version, while a copy's basename is available through its
    `DeviceLocation`. `locations` describes presence, not identity: `None`
    means "not scanned yet", an empty frozenset means "the track exists on no
    device". Persistence must preserve that distinction. Size and modification
    time are observations, not content hashes.
    """

    filename: str
    duration: TrackDuration
    tags: TrackTags = field(default_factory=TrackTags)
    locations: frozenset[DeviceLocation] | None = None
    track_id: TrackId = field(default_factory=TrackId)
    is_deleted: bool = False
    observations: tuple[TrackLocationObservation, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "observations", tuple(self.observations))
        if self.locations is None:
            if self.observations:
                raise InvalidTrackObservationError("an unscanned track cannot have location observations")
            return
        known = self.locations
        seen: set[DeviceLocation] = set()
        for observation in self.observations:
            if not isinstance(observation, TrackLocationObservation):
                raise InvalidTrackObservationError("track observations must be TrackLocationObservation values")
            if observation.location not in known:
                raise InvalidTrackObservationError("track observation refers to an unknown location")
            if observation.location in seen:
                raise InvalidTrackObservationError("track observations must not repeat a location")
            seen.add(observation.location)

    def __setattr__(self, name: str, value: object) -> None:
        if name == "track_id" and hasattr(self, "track_id"):
            raise AttributeError("track identity cannot be reassigned")
        object.__setattr__(self, name, value)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Track):
            return NotImplemented
        return self.track_id == other.track_id

    @property
    def meta_hash(self) -> TrackMetaHash:
        """Non-unique lookup hint; changes when tags change."""
        return TrackMetaHash.from_meta(self.tags.artist, self.tags.title, self.duration)


@dataclass(slots=True)
class TrackList:
    """Ordered entries, including repetitions (playlist semantics).

    Catalog uniqueness is enforced by the repository's stable TrackId key.
    """

    tracks: list[Track]

    def add_tracks(self, *items: Track) -> None:
        """Append entries in linear time, preserving intentional repetitions."""
        self.tracks.extend(items)

    def remove(self, item: Track) -> None:
        """Remove a track; raises `TrackNotInListError` if it is not in the list."""
        if item not in self.tracks:
            raise TrackNotInListError("track is not in the list")
        self.tracks.remove(item)

    def extend(self, items: Iterable[Track]) -> None:
        """Append an iterable without materializing it as positional arguments."""
        self.tracks.extend(items)

    def __iter__(self) -> Iterator[Track]:
        return iter(self.tracks)

    def __len__(self) -> int:
        return len(self.tracks)

    def __contains__(self, item: object) -> bool:
        return item in self.tracks
