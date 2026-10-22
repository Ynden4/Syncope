"""Domain models for audio tracks (ADR-0006)."""

import hashlib
import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Self
from uuid import uuid4

from syncope.domain.paths.models import DeviceLocation
from syncope.domain.tracks.errors import InvalidTrackDurationError, InvalidTrackIdError, TrackNotInListError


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


@dataclass(slots=True, eq=False)
class Track:
    """Audio track: metadata plus device presence.

    `locations` describes presence, not identity: `None` means "not scanned yet",
    an empty set means "the track exists on no device".
    """

    filename: str
    duration: TrackDuration
    artist: str | None = None
    title: str | None = None
    locations: frozenset[DeviceLocation] | None = None
    track_id: TrackId = field(default_factory=TrackId)
    is_deleted: bool = False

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
        """Non-unique lookup hint; changes when metadata changes."""
        return TrackMetaHash.from_meta(self.artist, self.title, self.duration)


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
