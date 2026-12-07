"""Internal helpers for deletion planning fingerprints and lease safety."""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
from datetime import datetime
from typing import TYPE_CHECKING, Any

from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.tracks.models import HASH_ALGORITHM_VERSION, TrackLocationObservation

if TYPE_CHECKING:
    from syncope.application.deletion.planner import DeletionPlanner


def _digest(payload: object) -> str:
    text = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _seconds(value: datetime) -> int:
    return int(value.timestamp())


def _full_digest(observation: TrackLocationObservation) -> str | None:
    digest = observation.full_hash
    if digest is None:
        return None
    if (
        digest.algorithm != "sha256"
        or digest.version != HASH_ALGORITHM_VERSION
        or digest.prefix_bytes is not None
        or digest.hashed_bytes != observation.size
    ):
        return None
    return digest.digest


def _releases_leases(method: Any) -> Any:
    """Close every acquired transport lease even when planning fails."""

    @functools.wraps(method)
    async def wrapper(self: DeletionPlanner, *args: Any, **kwargs: Any) -> Any:
        self._leases = []
        try:
            return await method(self, *args, **kwargs)
        finally:
            leases, self._leases = self._leases, []
            for lease in reversed(leases):
                with contextlib.suppress(BaseException):
                    await lease.aclose()

    return wrapper


def _location_key(location: DeviceLocation) -> tuple[str, str]:
    return location.device_id.value, location_keys(location).path_key


__all__ = ["_digest", "_full_digest", "_location_key", "_releases_leases", "_seconds"]
