from dataclasses import dataclass, field
from enum import StrEnum
from uuid import uuid4

from syncope.domain.paths.models import DeviceLocation, RelativePath
from syncope.domain.playlists.errors import InvalidPlaylistIdError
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


class PlaylistDiagnosticKind(StrEnum):
    """Stable per-file diagnostic codes of the playlist ingestion slice."""

    SCAN_ISSUE = "scan_issue"
    CONFLICTING_OBSERVATION = "conflicting_observation"
    UNSUPPORTED_FORMAT = "unsupported_format"
    UNSUPPORTED_HLS = "unsupported_hls"
    FILE_TOO_LARGE = "file_too_large"
    TOO_MANY_ENTRIES = "too_many_entries"
    INVALID_ENCODING = "invalid_encoding"
    SOURCE_CHANGED = "source_changed"
    READ_ERROR = "read_error"
    UNSUPPORTED_REFERENCE = "unsupported_reference"
    INVALID_PATH = "invalid_path"
    TRACK_NOT_FOUND = "track_not_found"
    TRACK_DELETED = "track_deleted"
    NO_RESOLVED_ENTRIES = "no_resolved_entries"


@dataclass(frozen=True, slots=True)
class PlaylistId:
    """Opaque persistent identity; unrelated to the playlist name or location."""

    value: str = field(default_factory=lambda: uuid4().hex)

    def __post_init__(self) -> None:
        if not self.value.strip():
            raise InvalidPlaylistIdError("playlist id must not be empty")


@dataclass(slots=True, eq=False)
class Playlist:
    """A single playlist file copy stored on a concrete device.

    Copies on different devices are separate `Playlist` objects (paths inside
    differ per device), so `location` is intentionally singular. `PlaylistId`
    is the stable entity identity; `location` is a separate unique physical key.
    Two playlists with the same name on different devices are different
    entities.
    """

    name: str
    filename: str  # may differ from `name`: the file name and the inner title are independent
    tracks: TrackList
    relative_path: RelativePath
    location: DeviceLocation
    format: PlaylistFormat
    playlist_id: PlaylistId = field(default_factory=PlaylistId)

    def __setattr__(self, name: str, value: object) -> None:
        if name == "playlist_id" and hasattr(self, "playlist_id"):
            raise AttributeError("playlist identity cannot be reassigned")
        object.__setattr__(self, name, value)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Playlist):
            return NotImplemented
        return self.playlist_id == other.playlist_id
