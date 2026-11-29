"""Playlist rendering."""

from __future__ import annotations

from syncope.application.dto.playlists import PlaylistDetails, PlaylistHeader
from syncope.application.dto.tasks import PlaylistTaskProgress, escape_control


def format_playlist_progress(task_id: str, progress: PlaylistTaskProgress) -> str:
    """Playlist counters committed with the latest file checkpoint."""
    suffix = f" path={escape_control(progress.path)}" if progress.path else ""
    return (
        f"[{task_id}] scanned={progress.scanned} candidates={progress.candidates} "
        f"processed={progress.processed} created={progress.created} updated={progress.updated} "
        f"skipped={progress.skipped} entries_resolved={progress.entries_resolved} "
        f"entries_skipped={progress.entries_skipped}{suffix}"
    )


def format_playlist_line(header: PlaylistHeader) -> str:
    """One playlist row: stable id, device, format, count and filename."""
    return (
        f"{header.playlist_id.value}  device={header.device_id.value}  {header.format.value}  "
        f"tracks={header.track_count}  {escape_control(header.filename)}  "
        f"{escape_control(header.raw_path)}"
    )


def format_playlist(details: PlaylistDetails) -> str:
    """Playlist header plus ordered `(position, track_id)` entries."""
    header = details.header
    lines = [format_playlist_line(header)]
    lines.append(f"name: {escape_control(header.name)}")
    lines.append(f"relative_path: {escape_control(header.relative_path)}")
    if not details.entries:
        lines.append("entries: none")
        return "\n".join(lines)
    lines.append("entries:")
    for entry in details.entries:
        lines.append(f"  {entry.position}: {entry.track_id.value}")
    return "\n".join(lines)


__all__ = ["format_playlist", "format_playlist_line", "format_playlist_progress"]
