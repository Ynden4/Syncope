"""SQL implementation of `TrackRepositoryProtocol` (ADR-0018, ADR-0020)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

from sqlalchemy import Table, bindparam, delete, insert, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from syncope.db.errors import DuplicateTrackError, RegexWorkerError, TrackNotFoundError
from syncope.db.mappers.tracks import (
    track_location_rows,
    track_scalar_values,
    track_to_domain,
    track_to_row,
)
from syncope.db.models.tracks import TrackLocationRow, TrackRow
from syncope.db.repositories._chunks import chunks
from syncope.db.repositories._integrity import raise_mapped
from syncope.db.repositories._regex import REGEX_IDS_TABLE, SubprocessRegexExecutor, replace_regex_ids
from syncope.db.repositories._track_query import (
    build_track_plan,
    regex_candidate_select,
)
from syncope.db.repositories.protocols import LocationResolverProtocol, RegexExecutorProtocol
from syncope.domain.tracks.filters import RegexTrackFilter, TrackQuery
from syncope.domain.tracks.models import Track, TrackId, TrackList

_TRACKS = cast(Table, TrackRow.__table__)
_TRACK_LOCATIONS = cast(Table, TrackLocationRow.__table__)

_LOCATION_FACT_COLUMNS = (
    "size",
    "modified_at",
    "last_observed_at",
    "source_task_id",
    "fast_hash_algorithm",
    "fast_hash_version",
    "fast_hash_digest",
    "fast_hash_bytes",
    "fast_hash_prefix_bytes",
    "full_hash_algorithm",
    "full_hash_version",
    "full_hash_digest",
    "full_hash_bytes",
    "full_hash_prefix_bytes",
)


class SqlTrackRepository:
    """Translate track queries and mutations into one shared AsyncSession."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        location_resolver: LocationResolverProtocol | None = None,
        regex_executor: RegexExecutorProtocol | None = None,
    ) -> None:
        self._session = session
        self._location_resolver = location_resolver
        self._regex_executor = regex_executor if regex_executor is not None else SubprocessRegexExecutor()

    async def find(self, query: TrackQuery) -> TrackList:
        plan = build_track_plan(query, self._location_resolver)
        try:
            if plan.regex_filters:
                await self._apply_regex_filters(plan.regex_filters, plan.predicates)
            statement = (
                select(TrackRow).options(selectinload(TrackRow.locations)).execution_options(populate_existing=True)
            )
            if plan.regex_filters:
                statement = statement.join(REGEX_IDS_TABLE, REGEX_IDS_TABLE.c.id == TrackRow.id)
            if plan.predicates:
                statement = statement.where(*plan.predicates)
            statement = statement.order_by(*plan.order_by)
            if plan.limit is not None:
                statement = statement.limit(plan.limit)
            rows = (await self._session.execute(statement)).scalars().all()
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="find tracks")
        return TrackList(tracks=[track_to_domain(row) for row in rows])

    async def add_tracks(self, tracks: Sequence[Track]) -> None:
        items = tuple(tracks)
        if not items:
            return
        identities = [track.track_id.value for track in items]
        if len(identities) != len(set(identities)):
            raise DuplicateTrackError("duplicate track ids in the add batch")
        try:
            await self._session.flush()
            existing = await self._existing_ids(identities)
            if existing:
                raise DuplicateTrackError(f"track id already exists: {sorted(existing)[0]}")
            rows = [track_to_row(track) for track in items]
            self._session.add_all(rows)
            await self._session.flush()
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="add tracks")

    async def save_tracks(self, tracks: Sequence[Track]) -> None:
        items = tuple(tracks)
        if not items:
            return
        identities = [track.track_id.value for track in items]
        if len(identities) != len(set(identities)):
            raise DuplicateTrackError("duplicate track ids in the save batch")
        try:
            await self._session.flush()
            existing = await self._existing_ids(identities)
            missing = [identity for identity in identities if identity not in existing]
            if missing:
                raise TrackNotFoundError(f"tracks not found: {', '.join(missing)}")
            retained_facts = await self._location_facts(identities)
            locations = [row for track in items for row in track_location_rows(track)]
            for row in locations:
                if all(getattr(row, name) is None for name in _LOCATION_FACT_COLUMNS):
                    previous = retained_facts.get((row.track_id, row.device_id, row.path_key))
                    if previous is not None:
                        for name in _LOCATION_FACT_COLUMNS:
                            setattr(row, name, previous[name])
            values = [{"b_track_id": track.track_id.value, **track_scalar_values(track)} for track in items]
            for value_chunk in chunks(values):
                await self._session.execute(
                    update(_TRACKS).where(_TRACKS.c.track_id == bindparam("b_track_id")),
                    list(value_chunk),
                )
            for id_chunk in chunks(identities):
                await self._session.execute(
                    delete(_TRACK_LOCATIONS).where(_TRACK_LOCATIONS.c.track_id.in_(list(id_chunk)))
                )
            for location_chunk in chunks(locations):
                await self._session.execute(
                    insert(_TRACK_LOCATIONS),
                    [self._location_values(row) for row in location_chunk],
                )
            await self._session.flush()
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="save tracks")

    async def remove_tracks(self, track_ids: Sequence[TrackId]) -> None:
        identities = list(dict.fromkeys(track_id.value for track_id in track_ids))
        if not identities:
            return
        try:
            await self._session.flush()
            for id_chunk in chunks(identities):
                await self._session.execute(
                    update(_TRACKS).where(_TRACKS.c.track_id.in_(list(id_chunk))).values(is_deleted=True)
                )
            await self._session.flush()
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="remove tracks")

    async def _apply_regex_filters(
        self,
        filters: Sequence[RegexTrackFilter],
        predicates: Sequence[Any],
    ) -> None:
        for index, regex_filter in enumerate(filters):
            statement = regex_candidate_select(regex_filter, predicates)
            if index:
                statement = statement.join(REGEX_IDS_TABLE, REGEX_IDS_TABLE.c.id == TrackRow.id)
            rows = (await self._session.execute(statement)).all()
            pairs = [(int(row[0]), str(row[1])) for row in rows if row[1] is not None]
            matched = await self._regex_executor.match(
                regex_filter.pattern,
                [value for _, value in pairs],
            )
            if len(matched) != len(pairs):
                raise RegexWorkerError("regex executor returned a mismatched result length")
            selected: list[int] = []
            seen: set[int] = set()
            for (track_pk, _), is_match in zip(pairs, matched, strict=True):
                if is_match and track_pk not in seen:
                    seen.add(track_pk)
                    selected.append(track_pk)
            await replace_regex_ids(self._session, selected)
            if not selected:
                break

    async def _existing_ids(self, identities: Sequence[str]) -> set[str]:
        existing: set[str] = set()
        for chunk in chunks(identities):
            result = await self._session.execute(select(TrackRow.track_id).where(TrackRow.track_id.in_(list(chunk))))
            existing.update(result.scalars().all())
        return existing

    async def _location_facts(self, identities: Sequence[str]) -> dict[tuple[str, str, str], dict[str, Any]]:
        """Existing observation facts keyed by physical location; preserved by `save_tracks`."""
        facts: dict[tuple[str, str, str], dict[str, Any]] = {}
        for id_chunk in chunks(identities):
            rows = (
                await self._session.execute(
                    select(TrackLocationRow).where(TrackLocationRow.track_id.in_(list(id_chunk)))
                )
            ).scalars()
            for row in rows:
                if all(getattr(row, name) is None for name in _LOCATION_FACT_COLUMNS):
                    continue
                facts[(row.track_id, row.device_id, row.path_key)] = {
                    name: getattr(row, name) for name in _LOCATION_FACT_COLUMNS
                }
        return facts

    @staticmethod
    def _location_values(row: TrackLocationRow) -> dict[str, Any]:
        values = {
            "track_id": row.track_id,
            "device_id": row.device_id,
            "path_key": row.path_key,
            "raw_path": row.raw_path,
            "platform": row.platform,
            "path_key_raw": row.path_key_raw,
            "path_key_folded": row.path_key_folded,
        }
        values.update({name: getattr(row, name) for name in _LOCATION_FACT_COLUMNS})
        return values
