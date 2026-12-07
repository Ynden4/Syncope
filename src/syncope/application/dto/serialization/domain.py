"""JSON projection of domain values and device cards for CLI output."""

from __future__ import annotations

from typing import Any

from syncope.application.dto.devices import DeviceCard
from syncope.application.dto.serialization.tasks import options_to_dict, record_to_dict
from syncope.domain.devices.models import DeviceRoot
from syncope.domain.tracks.models import FileHash, Track, TrackLocationObservation


def hash_to_dict(value: FileHash | None) -> dict[str, Any] | None:
    """Typed hash descriptor with its actual coverage."""
    if value is None:
        return None
    return {
        "algorithm": value.algorithm,
        "version": value.version,
        "digest": value.digest,
        "hashed_bytes": value.hashed_bytes,
        "prefix_bytes": value.prefix_bytes,
    }


def location_observation_to_dict(observation: TrackLocationObservation | None) -> dict[str, Any] | None:
    """Last observed file facts of one location; legacy rows stay unknown."""
    if observation is None:
        return None
    return {
        "size": observation.size,
        "modified_at": observation.modified_at.isoformat(),
        "last_observed_at": observation.last_observed_at.isoformat(),
        "source_task_id": observation.source_task_id,
        "fast_hash": hash_to_dict(observation.fast_hash),
        "full_hash": hash_to_dict(observation.full_hash),
    }


def track_to_dict(track: Track) -> dict[str, Any]:
    """Full catalog view: metadata, stable identity and location observations."""
    observations = {item.location: item for item in track.observations}
    locations: list[dict[str, Any]] | None = None
    if track.locations is not None:
        locations = [
            {
                "device_id": location.device_id.value,
                "raw_path": location.raw_path,
                "observation": location_observation_to_dict(observations.get(location)),
            }
            for location in sorted(track.locations, key=lambda item: (item.device_id.value, item.raw_path))
        ]
    return {
        "track_id": track.track_id.value,
        "filename": track.filename,
        "duration": track.duration.value,
        "deleted": track.is_deleted,
        "tags": {
            "artist": track.tags.artist,
            "title": track.tags.title,
            "album": track.tags.album,
            "album_artist": track.tags.album_artist,
            "year": track.tags.year,
            "track_number": track.tags.track_number,
            "disc_number": track.tags.disc_number,
            "bitrate": track.tags.bitrate,
            "format": None if track.tags.format is None else track.tags.format.value,
        },
        "raw_tags": {key: list(values) for key, values in track.tags.raw_tags},
        "locations": locations,
        "hash_availability": {
            "fast": any(item.fast_hash is not None for item in track.observations),
            "full": any(item.full_hash is not None for item in track.observations),
        },
    }


def root_to_dict(root: DeviceRoot) -> dict[str, str]:
    """One root mapping for device cards."""
    return {"slot": root.slot, "path": root.raw}


def card_to_dict(card: DeviceCard) -> dict[str, Any]:
    """Device card for CLI JSON output."""
    entry = card.entry
    return {
        "id": entry.device_id.value,
        "name": entry.name,
        "kind": entry.kind.value,
        "enabled": entry.enabled,
        "roots": [root_to_dict(root) for root in entry.roots],
        "excluded": [root_to_dict(root) for root in entry.excluded],
        "target_root": None if entry.target_root is None else root_to_dict(entry.target_root),
        "serial": entry.serial,
        "options": options_to_dict(entry.options),
        "fingerprint": entry.fingerprint,
        "runnable": card.runnable,
        "unavailable_reason": card.unavailable_reason,
        "config_error": entry.config_error,
        "availability": card.availability.value,
        "last_scan": None if card.last_scan is None else record_to_dict(card.last_scan),
    }
