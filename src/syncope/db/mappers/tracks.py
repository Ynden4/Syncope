"""Mapping between `Track` entities and ORM rows (ADR-0027)."""

from __future__ import annotations

import json
from typing import Any

from syncope.db._paths import location_keys
from syncope.db.errors import DatabaseMappingError, DuplicateLocationError
from syncope.db.mappers.tasks import from_db_datetime, to_db_datetime
from syncope.db.models.tracks import TrackLocationRow, TrackRow
from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.tracks.models import (
    FileHash,
    Track,
    TrackDuration,
    TrackFormat,
    TrackId,
    TrackLocationObservation,
    TrackTags,
)
from syncope.exceptions import DomainError


def _fold(value: str | None) -> str | None:
    return None if value is None else value.casefold()


def _raw_tags_json(tags: TrackTags) -> str | None:
    """Serialize bounded raw tags; an empty tuple stays `NULL`."""
    if not tags.raw_tags:
        return None
    return json.dumps({key: list(values) for key, values in tags.raw_tags}, ensure_ascii=False)


def _raw_tags_from_json(track_id: str, value: str | None) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Decode stored raw tags; malformed or out-of-bounds values are mapping errors."""
    if value is None:
        return ()
    try:
        data = json.loads(value)
        if not isinstance(data, dict):
            raise ValueError("raw tags must be a JSON object")
        items: list[tuple[str, tuple[str, ...]]] = []
        for key, values in data.items():
            if not isinstance(key, str) or not isinstance(values, list):
                raise ValueError("raw tags must map string keys to string arrays")
            if any(not isinstance(item, str) for item in values):
                raise ValueError("raw tag values must be strings")
            items.append((key, tuple(values)))
        return tuple(items)
    except (TypeError, ValueError) as exc:
        raise DatabaseMappingError(f"track {track_id!r} has malformed raw tags") from exc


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
        "raw_tags": _raw_tags_json(tags),
    }


def _hash_values(prefix: str, value: FileHash | None) -> dict[str, Any]:
    return {
        f"{prefix}_algorithm": None if value is None else value.algorithm,
        f"{prefix}_version": None if value is None else value.version,
        f"{prefix}_digest": None if value is None else value.digest,
        f"{prefix}_bytes": None if value is None else value.hashed_bytes,
        f"{prefix}_prefix_bytes": None if value is None else value.prefix_bytes,
    }


def _hash_from_row(row: TrackLocationRow, prefix: str) -> FileHash | None:
    algorithm = getattr(row, f"{prefix}_algorithm")
    if algorithm is None:
        return None
    version = getattr(row, f"{prefix}_version")
    digest = getattr(row, f"{prefix}_digest")
    hashed_bytes = getattr(row, f"{prefix}_bytes")
    if version is None or digest is None or hashed_bytes is None:
        raise DatabaseMappingError(f"track location hash {prefix!r} is incomplete")
    return FileHash(
        digest=digest,
        hashed_bytes=hashed_bytes,
        prefix_bytes=getattr(row, f"{prefix}_prefix_bytes"),
        algorithm=algorithm,
        version=version,
    )


def observation_values(observation: TrackLocationObservation) -> dict[str, Any]:
    """Column values of one location observation."""
    values: dict[str, Any] = {
        "size": observation.size,
        "modified_at": to_db_datetime(observation.modified_at),
        "last_observed_at": to_db_datetime(observation.last_observed_at),
        "source_task_id": observation.source_task_id,
    }
    values.update(_hash_values("fast_hash", observation.fast_hash))
    values.update(_hash_values("full_hash", observation.full_hash))
    return values


def observation_from_row(row: TrackLocationRow) -> TrackLocationObservation | None:
    """Build an observation; legacy rows with NULL facts stay unknown."""
    if row.size is None and row.modified_at is None and row.last_observed_at is None and row.source_task_id is None:
        return None
    if row.size is None or row.modified_at is None or row.last_observed_at is None or row.source_task_id is None:
        raise DatabaseMappingError(f"track location facts are incomplete for {row.device_id}:{row.path_key}")
    return TrackLocationObservation(
        location=DeviceLocation(device_id=DeviceId(row.device_id), raw_path=row.raw_path),
        size=row.size,
        modified_at=from_db_datetime(row.modified_at),
        last_observed_at=from_db_datetime(row.last_observed_at),
        source_task_id=row.source_task_id,
        fast_hash=_hash_from_row(row, "fast_hash"),
        full_hash=_hash_from_row(row, "full_hash"),
    )


def track_location_rows(track: Track) -> list[TrackLocationRow]:
    """Build location rows, rejecting platform-equivalent duplicates inside one track."""
    if track.locations is None:
        return []
    observations = {item.location: item for item in track.observations}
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
        observation = observations.get(location)
        rows.append(
            TrackLocationRow(
                track_id=track.track_id.value,
                device_id=location.device_id.value,
                path_key=keys.path_key,
                raw_path=location.raw_path,
                platform=keys.platform,
                path_key_raw=keys.path_key_raw,
                path_key_folded=keys.path_key_folded,
                **(observation_values(observation) if observation is not None else {}),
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
        observations: tuple[TrackLocationObservation, ...] = ()
        if row.locations_scanned:
            locations = frozenset(
                DeviceLocation(device_id=DeviceId(item.device_id), raw_path=item.raw_path) for item in row.locations
            )
            observations = tuple(
                observation
                for observation in (observation_from_row(item) for item in row.locations)
                if observation is not None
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
            raw_tags=_raw_tags_from_json(row.track_id, row.raw_tags),
        )
        return Track(
            filename=row.filename,
            duration=TrackDuration(row.duration),
            tags=tags,
            locations=locations,
            track_id=TrackId(row.track_id),
            is_deleted=row.is_deleted,
            observations=observations,
        )
    except DatabaseMappingError:
        raise
    except (DomainError, ValueError) as exc:
        raise _mapping_error(row.track_id, exc) from exc
