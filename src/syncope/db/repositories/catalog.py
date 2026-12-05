"""Catalog persistence: batch physical-path lookup and observation writes (ADR-0027).

The repository participates in the caller's UnitOfWork and never commits. It
looks up locations including soft-deleted tracks so that a tombstone keeps its
physical path and is never silently resurrected.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import cast

from sqlalchemy import Table, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from syncope.application.matching.ports import MatchingSideScope
from syncope.db._paths import location_keys
from syncope.db.errors import DuplicateLocationError, TrackNotFoundError
from syncope.db.mappers.tracks import observation_values, track_scalar_values, track_to_domain, track_to_row
from syncope.db.models.tracks import TrackLocationRow, TrackRow
from syncope.db.repositories._integrity import raise_mapped
from syncope.db.repositories._matching_scope import matching_location_predicate
from syncope.domain.devices.models import DeviceId
from syncope.domain.tracks.models import (
    HASH_ALGORITHM_VERSION,
    Track,
    TrackId,
    TrackLocationObservation,
)

_DIGEST_CHUNK = 500

_TRACKS = cast(Table, TrackRow.__table__)
_TRACK_LOCATIONS = cast(Table, TrackLocationRow.__table__)


class SqlCatalogRepository:
    """Batch catalog operations over the unit-of-work session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lookup_locations(self, keys: Sequence[tuple[DeviceId, str]]) -> Mapping[tuple[str, str], Track]:
        """Map `(device_id, path_key)` to its owning track, deleted tracks included."""
        pairs = {(device_id.value, path_key) for device_id, path_key in keys}
        if not pairs:
            return {}
        device_ids = sorted({device_id for device_id, _ in pairs})
        path_keys = sorted({path_key for _, path_key in pairs})
        try:
            rows = (
                await self._session.execute(
                    select(
                        TrackLocationRow.track_id,
                        TrackLocationRow.device_id,
                        TrackLocationRow.path_key,
                    ).where(
                        TrackLocationRow.device_id.in_(device_ids),
                        TrackLocationRow.path_key.in_(path_keys),
                    )
                )
            ).all()
            owners = {
                (row.device_id, row.path_key): row.track_id for row in rows if (row.device_id, row.path_key) in pairs
            }
            track_ids = sorted(set(owners.values()))
            if not track_ids:
                return {}
            track_rows = (
                (
                    await self._session.execute(
                        select(TrackRow)
                        .options(selectinload(TrackRow.locations))
                        .where(TrackRow.track_id.in_(track_ids))
                    )
                )
                .scalars()
                .all()
            )
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="lookup catalog locations")
        tracks = {row.track_id: track_to_domain(row) for row in track_rows}
        return {pair: tracks[track_id] for pair, track_id in owners.items() if track_id in tracks}

    async def lookup_unique_full_digests(
        self,
        digests: Sequence[str],
        *,
        scopes: Sequence[MatchingSideScope] = (),
    ) -> frozenset[str]:
        """Return digests owned by exactly one nondeleted catalog track.

        Percent-prefix hashes and other algorithm versions are not exact full
        identities and are never returned. A digest shared by two tracks is
        ambiguous and is excluded instead of being used as a content hint.
        When scopes are given, only locations inside those track areas count.
        """
        candidates = {digest for digest in digests if isinstance(digest, str) and digest}
        unique: set[str] = set()
        try:
            for start in range(0, len(candidates), _DIGEST_CHUNK):
                chunk = tuple(sorted(candidates)[start : start + _DIGEST_CHUNK])
                conditions = [
                    TrackLocationRow.full_hash_digest.in_(chunk),
                    TrackLocationRow.full_hash_algorithm == "sha256",
                    TrackLocationRow.full_hash_version == HASH_ALGORITHM_VERSION,
                    TrackLocationRow.full_hash_prefix_bytes.is_(None),
                    TrackRow.is_deleted.is_(False),
                ]
                if scopes:
                    conditions.append(or_(*[matching_location_predicate(scope) for scope in scopes]))
                rows = (
                    await self._session.execute(
                        select(TrackLocationRow.full_hash_digest, TrackLocationRow.track_id)
                        .join(TrackRow, TrackRow.track_id == TrackLocationRow.track_id)
                        .where(*conditions)
                    )
                ).all()
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="lookup unique catalog digests")
        owners: dict[str, set[str]] = {}
        for digest, track_id in rows:
            if digest is None:
                continue
            owners.setdefault(digest, set()).add(track_id)
        for digest, track_ids in owners.items():
            if len(track_ids) == 1:
                unique.add(digest)
        return frozenset(unique)

    async def ingest_locations(
        self,
        track_id: TrackId,
        observations: Sequence[TrackLocationObservation],
    ) -> int:
        """Attach exact target observations to one existing catalog track.

        A location already owned by another track is refused. Re-ingesting the
        same owner updates the persisted facts idempotently. Returns the number
        of newly inserted location rows.
        """
        if type(track_id) is not TrackId:
            raise DuplicateLocationError("a full-sync target ingest requires a TrackId")
        try:
            exists = (
                await self._session.execute(
                    select(TrackRow.track_id).where(TrackRow.track_id == track_id.value).limit(1)
                )
            ).scalar_one_or_none()
            if exists is None:
                raise TrackNotFoundError(f"track not found: {track_id.value}")
            inserted = 0
            for observation in observations:
                if type(observation) is not TrackLocationObservation:
                    raise DuplicateLocationError("ingest observations must be TrackLocationObservation values")
                keys = location_keys(observation.location)
                row = (
                    await self._session.execute(
                        select(TrackLocationRow)
                        .where(
                            TrackLocationRow.device_id == observation.location.device_id.value,
                            TrackLocationRow.path_key == keys.path_key,
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if row is None:
                    row = TrackLocationRow(
                        track_id=track_id.value,
                        device_id=observation.location.device_id.value,
                        path_key=keys.path_key,
                        raw_path=observation.location.raw_path,
                        platform=keys.platform,
                        path_key_raw=keys.path_key_raw,
                        path_key_folded=keys.path_key_folded,
                    )
                    for name, value in observation_values(observation).items():
                        setattr(row, name, value)
                    self._session.add(row)
                    inserted += 1
                    continue
                if row.track_id != track_id.value:
                    raise DuplicateLocationError(
                        f"location {observation.location.device_id.value}:{keys.path_key} belongs to another track"
                    )
                for name, value in observation_values(observation).items():
                    setattr(row, name, value)
            await self._session.flush()
            return inserted
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="ingest full-sync locations")

    async def apply_batch(self, created: Sequence[Track], updated: Sequence[Track]) -> None:
        """Insert new tracks and update existing metadata/observations in place."""
        try:
            if created:
                self._session.add_all([track_to_row(track) for track in created])
                await self._session.flush()
            for track in updated:
                await self._session.execute(
                    update(_TRACKS)
                    .where(_TRACKS.c.track_id == track.track_id.value)
                    .values(**track_scalar_values(track))
                )
                for observation in track.observations:
                    keys = location_keys(observation.location)
                    await self._session.execute(
                        update(_TRACK_LOCATIONS)
                        .where(
                            _TRACK_LOCATIONS.c.track_id == track.track_id.value,
                            _TRACK_LOCATIONS.c.device_id == observation.location.device_id.value,
                            _TRACK_LOCATIONS.c.path_key == keys.path_key,
                        )
                        .values(
                            raw_path=observation.location.raw_path,
                            platform=keys.platform,
                            path_key_raw=keys.path_key_raw,
                            path_key_folded=keys.path_key_folded,
                            **observation_values(observation),
                        )
                    )
            await self._session.flush()
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="apply catalog batch")
