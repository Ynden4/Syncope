"""Mapping between `Track` entities and ORM rows."""

from __future__ import annotations

from typing import Any

from syncope.db._paths import location_keys
from syncope.db.errors import DatabaseMappingError, DuplicateLocationError
from syncope.db.models.tracks import TrackLocationRow, TrackRow
from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.tracks.models import Track, TrackDuration, TrackFormat, TrackId, TrackTags
from syncope.exceptions import DomainError


def _fold(value: str | None) -> str | None:
    return None if value is None else value.casefold()


def track_scalar_values(track: Track) -> dict[str, Any]:
    """Column values updated by `save_tracks`; identity and locations are separate."""
    tags = track.tags
    return {
        "filename": track.filename,
        "filename_fold": track.filename.casefold(),
        "duration": track.duration.value,
        "meta_hash": track.meta_hash.value,
        "is_deleted": track.is_deleted,
        "locations_scanned": track.locations is not None,
        "artist": tags.artist,
        "title": tags.title,
        "album": tags.album,
        "album_artist": tags.album_artist,
        "artist_fold": _fold(tags.artist),
        "title_fold": _fold(tags.title),
        "album_fold": _fold(tags.album),
        "year": tags.year,
        "track_number": tags.track_number,
        "disc_number": tags.disc_number,
        "bitrate": tags.bitrate,
        "format": None if tags.format is None else tags.format.value,
    }


def track_location_rows(track: Track) -> list[TrackLocationRow]:
    """Build location rows, rejecting platform-equivalent duplicates inside one track."""
    if track.locations is None:
        return []
    rows: list[TrackLocationRow] = []
    seen: set[tuple[str, str]] = set()
    for location in track.locations:
        keys = location_keys(location)
        identity = (location.device_id.value, keys.path_key)
        if identity in seen:
            raise DuplicateLocationError(
                f"duplicate location for track {track.track_id.value}: {location.device_id.value}:{keys.path_key}"
            )
        seen.add(identity)
        rows.append(
            TrackLocationRow(
                track_id=track.track_id.value,
                device_id=location.device_id.value,
                path_key=keys.path_key,
                raw_path=location.raw_path,
                platform=keys.platform,
                path_key_raw=keys.path_key_raw,
                path_key_folded=keys.path_key_folded,
            )
        )
    return rows


def apply_track_row(row: TrackRow, track: Track) -> None:
    """Populate a new row from a domain entity, including locations.

    Persistent rows are updated through Core statements in the repository so
    that replacing locations does not depend on ORM collection semantics.
    """
    for name, value in track_scalar_values(track).items():
        setattr(row, name, value)
    row.track_id = track.track_id.value
    row.locations = track_location_rows(track)


def track_to_row(track: Track) -> TrackRow:
    row = TrackRow()
    apply_track_row(row, track)
    return row


def _mapping_error(track_id: str, exc: Exception) -> DatabaseMappingError:
    return DatabaseMappingError(f"cannot map track {track_id!r}: {exc}")


def track_to_domain(row: TrackRow) -> Track:
    """Build a domain entity from an eagerly loaded row."""
    try:
        if not row.locations_scanned and row.locations:
            raise DatabaseMappingError(f"track {row.track_id!r} has locations but is marked unscanned")
        locations = None
        if row.locations_scanned:
            locations = frozenset(
                DeviceLocation(device_id=DeviceId(item.device_id), raw_path=item.raw_path) for item in row.locations
            )
        track_format = None if row.format is None else TrackFormat(row.format)
        tags = TrackTags(
            artist=row.artist,
            title=row.title,
            album=row.album,
            album_artist=row.album_artist,
            year=row.year,
            track_number=row.track_number,
            disc_number=row.disc_number,
            bitrate=row.bitrate,
            format=track_format,
        )
        return Track(
            filename=row.filename,
            duration=TrackDuration(row.duration),
            tags=tags,
            locations=locations,
            track_id=TrackId(row.track_id),
            is_deleted=row.is_deleted,
        )
    except DatabaseMappingError:
        raise
    except (DomainError, ValueError) as exc:
        raise _mapping_error(row.track_id, exc) from exc
