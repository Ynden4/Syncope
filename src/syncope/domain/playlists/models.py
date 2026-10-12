from dataclasses import dataclass
from enum import StrEnum

from syncope.domain.paths.models import DeviceLocation, RelativePath
from syncope.domain.tracks.models import TrackList


class PlaylistFormat(StrEnum):
    """Playlist file formats; the primary one is M3U8 (UTF-8)."""

    M3U8 = "m3u8"
    M3U = "m3u"
    PLS = "pls"
    XSPF = "xspf"
    WPL = "wpl"
    AIMPPL = "aimppl"
    FPL = "fpl"


@dataclass(slots=True)
class Playlist:
    """A single playlist file copy stored on a concrete device.

    Copies on different devices are separate `Playlist` objects (paths inside
    differ per device), so `location` is intentionally singular.
    """

    name: str
    filename: str  # may differ from `name`: the file name and the inner title are independent
    tracks: TrackList
    relative_path: RelativePath
    location: DeviceLocation
    format: PlaylistFormat
