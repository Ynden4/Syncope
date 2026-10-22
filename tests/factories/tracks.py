"""Factories for track domain objects (`syncope.domain.tracks`)."""

from syncope.domain.paths.models import DeviceLocation
from syncope.domain.tracks.models import Track, TrackDuration, TrackList


def make_duration(seconds: int = 180) -> TrackDuration:
    """Build a track duration in whole seconds."""
    return TrackDuration(value=seconds)


def make_track(
    *,
    filename: str = "song.mp3",
    duration: int = 180,
    artist: str | None = "Artist",
    title: str | None = "Title",
    locations: frozenset[DeviceLocation] | None = None,
) -> Track:
    """Build a track; `locations=None` means "not scanned yet"."""
    return Track(
        filename=filename,
        duration=make_duration(duration),
        artist=artist,
        title=title,
        locations=locations,
    )


def make_track_list(*tracks: Track) -> TrackList:
    """Build a track list from the given tracks, preserving order."""
    return TrackList(tracks=list(tracks))
