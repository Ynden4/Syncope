"""Factories for track domain objects (`syncope.domain.tracks`)."""

from syncope.domain.paths.models import DeviceLocation
from syncope.domain.tracks.models import Track, TrackDuration, TrackFormat, TrackId, TrackList, TrackTags


def make_duration(seconds: int = 180) -> TrackDuration:
    """Build a track duration in whole seconds."""
    return TrackDuration(value=seconds)


def make_tags(
    *,
    artist: str | None = "Artist",
    title: str | None = "Title",
    album: str | None = None,
    album_artist: str | None = None,
    year: int | None = None,
    track_number: int | None = None,
    disc_number: int | None = None,
    bitrate: int | None = None,
    track_format: TrackFormat | None = None,
) -> TrackTags:
    """Build editable track tags; `format` stays `None` unless given."""
    return TrackTags(
        artist=artist,
        title=title,
        album=album,
        album_artist=album_artist,
        year=year,
        track_number=track_number,
        disc_number=disc_number,
        bitrate=bitrate,
        format=track_format,
    )


def make_track(
    *,
    filename: str = "song.mp3",
    duration: int = 180,
    tags: TrackTags | None = None,
    locations: frozenset[DeviceLocation] | None = None,
    track_id: TrackId | None = None,
    is_deleted: bool = False,
) -> Track:
    """Build a track; `locations=None` means "not scanned yet"."""
    return Track(
        filename=filename,
        duration=make_duration(duration),
        tags=make_tags() if tags is None else tags,
        locations=locations,
        track_id=TrackId() if track_id is None else track_id,
        is_deleted=is_deleted,
    )


def make_track_list(*tracks: Track) -> TrackList:
    """Build a track list from the given tracks, preserving order."""
    return TrackList(tracks=list(tracks))
