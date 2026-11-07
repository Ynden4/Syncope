"""Mapping between `Playlist` entities and ORM rows."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

from syncope.db._paths import location_keys
from syncope.db.errors import DatabaseMappingError
from syncope.db.mappers.tracks import track_to_domain
from syncope.db.models.playlists import PlaylistEntryRow, PlaylistRow
from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import DeviceLocation, RelativePath
from syncope.domain.playlists.models import Playlist, PlaylistFormat, PlaylistId
from syncope.domain.tracks.models import TrackList
from syncope.exceptions import DomainError


def playlist_scalar_values(playlist: Playlist) -> dict[str, Any]:
    """Column values updated by `save_playlists`; identity and entries are separate."""
    keys = location_keys(playlist.location)
    return {
        "name": playlist.name,
        "name_fold": playlist.name.casefold(),
        "filename": playlist.filename,
        "relative_path": str(playlist.relative_path.value),
        "device_id": playlist.location.device_id.value,
        "raw_path": playlist.location.raw_path,
        "location_key": keys.path_key,
        "format": playlist.format.value,
    }


def playlist_entry_rows(playlist: Playlist) -> list[PlaylistEntryRow]:
    """Build ordered entries; repeated tracks keep distinct positions."""
    return [
        PlaylistEntryRow(position=position, track_id=track.track_id.value)
        for position, track in enumerate(playlist.tracks)
    ]


def apply_playlist_row(row: PlaylistRow, playlist: Playlist) -> None:
    """Populate a new row from a domain entity, including entries."""
    for name, value in playlist_scalar_values(playlist).items():
        setattr(row, name, value)
    row.playlist_id = playlist.playlist_id.value
    row.entries = playlist_entry_rows(playlist)


def playlist_to_row(playlist: Playlist) -> PlaylistRow:
    row = PlaylistRow()
    apply_playlist_row(row, playlist)
    return row


def playlist_to_domain(row: PlaylistRow) -> Playlist:
    """Build a domain entity from a row with entries and tracks eagerly loaded."""
    try:
        tracks = []
        for entry in sorted(row.entries, key=lambda item: item.position):
            if entry.track is None:
                raise DatabaseMappingError(f"playlist {row.playlist_id!r} references a missing track")
            tracks.append(track_to_domain(entry.track))
        return Playlist(
            name=row.name,
            filename=row.filename,
            tracks=TrackList(tracks=tracks),
            relative_path=RelativePath(PurePosixPath(row.relative_path)),
            location=DeviceLocation(device_id=DeviceId(row.device_id), raw_path=row.raw_path),
            format=PlaylistFormat(row.format),
            playlist_id=PlaylistId(row.playlist_id),
        )
    except DatabaseMappingError:
        raise
    except (DomainError, ValueError) as exc:
        raise DatabaseMappingError(f"cannot map playlist {row.playlist_id!r}: {exc}") from exc
