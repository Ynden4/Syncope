from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from enum import StrEnum

from syncope.domain.paths.models import DeviceLocation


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
    DSF = "dsf"
    DFF = "dff"
    ALAC = "alac"
    APE = "ape"
    M4A = "m4a"
    M4B = "m4b"
    M4R = "m4r"


class InvalidTrackDurationError(ValueError):
    """Raised when a track duration is not a positive number of seconds."""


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
