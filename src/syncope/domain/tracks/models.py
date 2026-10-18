"""Domain models for audio tracks (ADR-0006)."""

import hashlib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from enum import StrEnum
from typing import Self

from syncope.domain.paths.models import DeviceLocation
from syncope.domain.tracks.errors import InvalidTrackDurationError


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
    """Stable identity of a logical track: the meta-hash of ADR-0006.

    Computed as SHA-256 over normalized `artist|title|duration`. It is the
    business key for matching, deduplication and lookup. For the database use
    a surrogate primary key with a unique index on this value: editing tags
    (e.g. via the tag organizer) changes the hash.
    """

    value: str

    @classmethod
    def from_meta(cls, artist: str | None, title: str | None, duration: "TrackDuration") -> Self:
        """Build the meta-hash from artist, title and duration."""
        payload = f"{_normalize_meta(artist)}|{_normalize_meta(title)}|{duration.value}"
        return cls(value=hashlib.sha256(payload.encode("utf-8")).hexdigest())


@dataclass(slots=True, frozen=True)
class TrackDuration:
    """Duration of a track in whole seconds."""

    value: int

    def __post_init__(self) -> None:
        if self.value <= 0:
            raise InvalidTrackDurationError(f"track duration must be positive, got {self.value}")

    def get_duration_text(self) -> str:
        """Human-readable duration: `H:MM:SS` when hours are present, otherwise `M:SS`."""
        hours, rest = divmod(self.value, 3600)
        minutes, seconds = divmod(rest, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes}:{seconds:02d}"


@dataclass(slots=True)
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

    @property
    def track_id(self) -> TrackId:
        """Identity of the track: meta-hash of artist, title and duration (ADR-0006)."""
        return TrackId.from_meta(self.artist, self.title, self.duration)


@dataclass(slots=True)
class TrackList:
    """Ordered collection of tracks; order is meaningful for playlists."""

    tracks: list[Track]

    def add_tracks(self, *items: Track) -> None:
        """Append tracks that are not in the list yet, preserving order."""
        for item in items:
            if item not in self.tracks:
                self.tracks.append(item)

    def remove(self, item: Track) -> None:
        #ValueError убрать надо, заменить на ошибку домена соответствующую
        """Remove a track; raises `ValueError` if it is not in the list."""
        self.tracks.remove(item)

    def extend(self, items: Iterable[Track]) -> None:
        """Append many tracks, preserving order and uniqueness."""
        self.add_tracks(*items)

    def __iter__(self) -> Iterator[Track]:
        return iter(self.tracks)

    def __len__(self) -> int:
        return len(self.tracks)

    def __contains__(self, item: object) -> bool:
        return item in self.tracks
