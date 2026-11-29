"""Catalog track rendering."""

from __future__ import annotations

from syncope.application.dto.tasks import CatalogTaskProgress, escape_control
from syncope.domain.tracks.models import Track


def format_catalog_progress(task_id: str, progress: CatalogTaskProgress) -> str:
    """Catalog counters committed with the latest batch."""
    suffix = f" path={escape_control(progress.path)}" if progress.path else ""
    return (
        f"[{task_id}] scanned={progress.scanned} eligible={progress.eligible} processed={progress.processed} "
        f"created={progress.created} updated={progress.updated} skipped={progress.skipped} "
        f"metadata_errors={progress.metadata_errors} hash_errors={progress.hash_errors}{suffix}"
    )


def format_track_line(track: Track) -> str:
    """One catalog row: stable id, format, duration and primary filename."""
    tags = track.tags
    artist = escape_control(tags.artist) if tags.artist else "-"
    title = escape_control(tags.title) if tags.title else "-"
    track_format = "-" if tags.format is None else tags.format.value
    deleted = " deleted" if track.is_deleted else ""
    return (
        f"{track.track_id.value}  {track_format}  {track.duration.get_duration_text()}  "
        f"{artist} - {title}  {escape_control(track.filename)}{deleted}"
    )


def format_track(track: Track) -> str:
    """Detailed track view including per-location observations."""
    lines = [format_track_line(track)]
    lines.append(f"meta_hash: {track.meta_hash.value}")
    if track.tags.album is not None:
        lines.append(f"album: {escape_control(track.tags.album)}")
    if track.tags.album_artist is not None:
        lines.append(f"album_artist: {escape_control(track.tags.album_artist)}")
    if track.tags.year is not None:
        lines.append(f"year: {track.tags.year}")
    if track.tags.bitrate is not None:
        lines.append(f"bitrate: {track.tags.bitrate}")
    if track.tags.raw_tags:
        rendered = "; ".join(
            f"{escape_control(key)}={' | '.join(escape_control(value) for value in values)}"
            for key, values in track.tags.raw_tags
        )
        lines.append(f"raw_tags: {rendered}")
    observations = {item.location: item for item in track.observations}
    if track.locations is None:
        lines.append("locations: not scanned")
    elif not track.locations:
        lines.append("locations: none")
    else:
        lines.append("locations:")
        for location in sorted(track.locations, key=lambda item: (item.device_id.value, item.raw_path)):
            lines.append(f"  - [{location.device_id.value}] {escape_control(location.raw_path)}")
            observation = observations.get(location)
            if observation is None:
                lines.append("    facts: unknown (legacy)")
                continue
            lines.append(
                f"    size={observation.size} mtime={observation.modified_at.isoformat()} "
                f"observed={observation.last_observed_at.isoformat()} task={observation.source_task_id}"
            )
            lines.append(
                f"    fast_hash={'yes' if observation.fast_hash else 'no'} "
                f"full_hash={'yes' if observation.full_hash else 'no'}"
            )
    return "\n".join(lines)


__all__ = ["format_catalog_progress", "format_track", "format_track_line"]
