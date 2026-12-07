"""JSON projection of playlist views for CLI output."""

from __future__ import annotations

from typing import Any

from syncope.application.dto.playlists import (
    PlaylistDetails,
    PlaylistEntryView,
    PlaylistHeader,
)


def playlist_header_to_dict(header: PlaylistHeader) -> dict[str, Any]:
    """List/show representation of one physical playlist copy."""
    return {
        "playlist_id": header.playlist_id.value,
        "device_id": header.device_id.value,
        "name": header.name,
        "filename": header.filename,
        "format": header.format.value,
        "raw_path": header.raw_path,
        "relative_path": header.relative_path,
        "track_count": header.track_count,
    }


def playlist_entry_to_dict(entry: PlaylistEntryView) -> dict[str, Any]:
    """One saved playlist position and its resolved track id."""
    return {"position": entry.position, "track_id": entry.track_id.value}


def playlist_details_to_dict(details: PlaylistDetails) -> dict[str, Any]:
    """Header plus ordered entries; no track metadata is loaded."""
    payload = playlist_header_to_dict(details.header)
    payload["entries"] = [playlist_entry_to_dict(entry) for entry in details.entries]
    return payload
