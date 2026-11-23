"""Hash policy compatibility checks shared by the fast/full hash rules."""

from __future__ import annotations

from syncope.domain.tracks.models import FileHash, TrackLocationObservation

type FastHashKey = tuple[str, int, int | None, int, str]
type FullHashKey = tuple[str, int, int, str]


def _covers_observed_bytes(observation: TrackLocationObservation, value: FileHash) -> bool:
    expected = observation.size if value.prefix_bytes is None else min(observation.size, value.prefix_bytes)
    return value.hashed_bytes == expected


def fast_hash_key(observation: TrackLocationObservation) -> FastHashKey | None:
    """Key only compatible fast observations with a positive, actually covered digest."""
    value = observation.fast_hash
    if value is None or value.hashed_bytes <= 0 or not _covers_observed_bytes(observation, value):
        return None
    return (value.algorithm, value.version, value.prefix_bytes, value.hashed_bytes, value.digest)


def full_hash_key(observation: TrackLocationObservation) -> FullHashKey | None:
    """Key only complete full observations of the whole non-empty file."""
    value = observation.full_hash
    if value is None or observation.size <= 0 or value.prefix_bytes is not None:
        return None
    if value.hashed_bytes != observation.size or not _covers_observed_bytes(observation, value):
        return None
    return (value.algorithm, value.version, value.hashed_bytes, value.digest)


__all__ = ["FastHashKey", "FullHashKey", "fast_hash_key", "full_hash_key"]
