"""SQL predicates for one physical matching side scope."""

from __future__ import annotations

from sqlalchemy import ColumnElement, and_, exists, false, func, not_, or_, select
from sqlalchemy.orm import InstrumentedAttribute

from syncope.application.matching.paths import scope_path_key
from syncope.application.matching.ports import MatchingSideScope
from syncope.db._paths import POSIX, WINDOWS
from syncope.db.models.tracks import TrackLocationRow, TrackRow
from syncope.domain.devices.models import DeviceKind, device_path


def _platform(kind: DeviceKind) -> str:
    return WINDOWS if kind is DeviceKind.WINDOWS else POSIX


def _under(column: InstrumentedAttribute[str], key: str) -> ColumnElement[bool]:
    prefix = key.rstrip("/") + "/"
    return func.substr(column, 1, len(prefix)) == prefix


def _deeper_roots(kind: DeviceKind, denied: str, roots: tuple[str, ...]) -> tuple[str, ...]:
    denied_path = device_path(kind, denied)
    return tuple(
        root
        for root in roots
        if len(device_path(kind, root).parts) > len(denied_path.parts)
        and device_path(kind, root).is_relative_to(denied_path)
    )


def matching_location_predicate(scope: MatchingSideScope) -> ColumnElement[bool]:
    """Location-level scope: device, allowed roots, role denials and exclusions."""
    if not scope.roots:
        return false()
    parts: list[ColumnElement[bool]] = [
        TrackLocationRow.device_id == scope.device_id.value,
        TrackLocationRow.platform == _platform(scope.kind),
    ]
    allowed = or_(*[_under(TrackLocationRow.path_key, scope_path_key(scope.kind, root)) for root in scope.roots])
    denied_parts: list[ColumnElement[bool]] = []
    for denied in scope.denied:
        denied_key = scope_path_key(scope.kind, denied)
        clause = or_(
            TrackLocationRow.path_key == denied_key,
            _under(TrackLocationRow.path_key, denied_key),
        )
        reallow = _deeper_roots(scope.kind, denied, scope.roots)
        if reallow:
            clause = and_(
                clause,
                not_(or_(*[_under(TrackLocationRow.path_key, scope_path_key(scope.kind, root)) for root in reallow])),
            )
        denied_parts.append(clause)
    if denied_parts:
        allowed = and_(allowed, not_(or_(*denied_parts)))
    parts.append(allowed)
    if scope.excluded:
        parts.append(
            not_(
                or_(
                    *[
                        or_(
                            TrackLocationRow.path_key == scope_path_key(scope.kind, item),
                            _under(TrackLocationRow.path_key, scope_path_key(scope.kind, item)),
                        )
                        for item in scope.excluded
                    ]
                )
            )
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
