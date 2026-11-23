"""SQL predicates for one physical matching side scope."""

from __future__ import annotations

from sqlalchemy import ColumnElement, and_, exists, func, not_, or_, select
from sqlalchemy.orm import InstrumentedAttribute

from syncope.application.matching.paths import scope_path_key
from syncope.application.matching.ports import MatchingSideScope
from syncope.db._paths import POSIX, WINDOWS
from syncope.db.models.tracks import TrackLocationRow, TrackRow
from syncope.domain.devices.models import DeviceKind


def _platform(kind: DeviceKind) -> str:
    return WINDOWS if kind is DeviceKind.WINDOWS else POSIX


def _under(column: InstrumentedAttribute[str], key: str) -> ColumnElement[bool]:
    prefix = key.rstrip("/") + "/"
    return func.substr(column, 1, len(prefix)) == prefix


def matching_location_predicate(scope: MatchingSideScope) -> ColumnElement[bool]:
    """Location-level scope: device, optional platform, roots and exclusions."""
    parts: list[ColumnElement[bool]] = [TrackLocationRow.device_id == scope.device_id.value]
    if not scope.roots:
        return and_(*parts)
    parts.append(TrackLocationRow.platform == _platform(scope.kind))
    parts.append(or_(*[_under(TrackLocationRow.path_key, scope_path_key(scope.kind, root)) for root in scope.roots]))
    if scope.excluded:
        parts.append(
            not_(or_(*[_under(TrackLocationRow.path_key, scope_path_key(scope.kind, item)) for item in scope.excluded]))
        )
    return and_(*parts)


def matching_scope_predicate(scope: MatchingSideScope) -> ColumnElement[bool]:
    """Require a track to have at least one in-scope location."""
    statement = select(TrackLocationRow.track_id).where(
        TrackLocationRow.track_id == TrackRow.track_id,
        matching_location_predicate(scope),
    )
    return exists(statement.correlate(TrackRow))


__all__ = ["matching_location_predicate", "matching_scope_predicate"]
