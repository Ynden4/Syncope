"""Factories for playlist domain objects (`syncope.domain.playlists`)."""

from factories.paths import make_location, make_relative
from syncope.domain.paths.models import DeviceLocation, RelativePath
from syncope.domain.playlists.models import Playlist, PlaylistFormat, PlaylistId
from syncope.domain.tracks.models import TrackList


def make_playlist(
    *,
    name: str = "Mix",
    filename: str = "mix.m3u8",
    tracks: TrackList | None = None,
    relative_path: RelativePath | None = None,
    location: DeviceLocation | None = None,
    format: PlaylistFormat = PlaylistFormat.M3U8,  # noqa: A002
    playlist_format: PlaylistFormat | None = None,
    playlist_id: PlaylistId | None = None,
) -> Playlist:
    """Build a playlist copy; defaults describe one file on the default Windows device.

    `playlist_format` is accepted as an explicit alias for callers that avoid
    shadowing the built-in `format` name.
    """
    resolved_format = playlist_format if playlist_format is not None else format
    return Playlist(
        name=name,
        filename=filename,
        tracks=TrackList(tracks=[]) if tracks is None else tracks,
        relative_path=make_relative(f"Mix/{filename}") if relative_path is None else relative_path,
        location=make_location(raw_path=r"C:\Music\Mix\mix.m3u8") if location is None else location,
        format=resolved_format,
        playlist_id=PlaylistId() if playlist_id is None else playlist_id,
    )
