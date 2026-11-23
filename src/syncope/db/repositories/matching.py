"""Scoped read repository for the matching snapshot (ADR-0009)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload, with_loader_criteria

from syncope.application.matching.builtin_rules.normalize import normalize_comparison_text
from syncope.application.matching.paths import scope_contains
from syncope.application.matching.ports import MatchingSideScope, MatchingTrack
from syncope.db._paths import location_keys
from syncope.db.errors import DatabaseMappingError
from syncope.db.mappers.tracks import observation_from_row
from syncope.db.models.tracks import TrackLocationRow, TrackRow
from syncope.db.repositories._matching_scope import matching_location_predicate, matching_scope_predicate
from syncope.domain.tracks.models import TrackId, TrackLocationObservation
from syncope.exceptions import DomainError


class SqlMatchingReadRepository:
    """Read one side of a matching snapshot from the caller's session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def load_side(self, scope: MatchingSideScope) -> tuple[MatchingTrack, ...]:
        """Return tracks with at least one in-scope location, ordered by TrackId."""
        statement = (
            select(TrackRow)
            .options(
                selectinload(TrackRow.locations),
                with_loader_criteria(TrackLocationRow, matching_location_predicate(scope), include_aliases=True),
            )
            .where(TrackRow.is_deleted.is_(False), matching_scope_predicate(scope))
            .order_by(TrackRow.track_id)
            .limit(scope.limit + 1)
        )
        rows = (await self._session.execute(statement)).scalars().all()
        tracks: list[MatchingTrack] = []
        for row in rows:
            locations = [
                location
                for location in row.locations
                if location.device_id == scope.device_id.value and self._in_scope(scope, location.raw_path)
            ]
            if not locations:
                continue
            observations: list[TrackLocationObservation] = []
            for location in locations:
                observation = observation_from_row(location)
                if observation is not None:
                    observations.append(observation)
            observations.sort(key=lambda item: (item.location.device_id.value, location_keys(item.location).path_key))
            tracks.append(
                MatchingTrack(
                    track_id=TrackId(row.track_id),
                    filename=row.filename,
                    artist=normalize_comparison_text(row.artist),
                    title=normalize_comparison_text(row.title),
                    duration=row.duration,
                    side=scope.side,
                    observations=tuple(observations),
                )
            )
        return tuple(tracks)

    @staticmethod
    def _in_scope(scope: MatchingSideScope, raw_path: str) -> bool:
        if not scope.roots:
            return True
        try:
            return scope_contains(scope.kind, raw_path, scope.roots, scope.excluded)
        except DomainError as exc:
            raise DatabaseMappingError(f"invalid stored location {raw_path!r}: {exc}") from exc


__all__ = ["SqlMatchingReadRepository"]
