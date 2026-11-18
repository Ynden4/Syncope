"""Translation of `TrackQuery` criteria into SQLAlchemy expressions."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, and_, exists, false, func, or_, select
from sqlalchemy.orm import InstrumentedAttribute

from syncope.db._paths import POSIX, WINDOWS, location_keys
from syncope.db.errors import UnsupportedTrackFilterError
from syncope.db.models.playlists import PlaylistEntryRow, PlaylistRow
from syncope.db.models.tracks import TrackLocationRow, TrackRow
from syncope.db.repositories.protocols import LocationResolverProtocol
from syncope.domain.sorting import SortOrder
from syncope.domain.tracks.filters import (
    AfterTrackIdFilter,
    CanonicalTrackLocationFilter,
    DeviceTrackFilter,
    DeviceTrackLocationFilter,
    DurationTrackFilter,
    FilenameTrackFilter,
    FormatTrackFilter,
    LimitTrackFilter,
    RegexTarget,
    RegexTrackFilter,
    RelativeTrackLocationFilter,
    SortTracksFilter,
    TagTrackFilter,
    TextTrackFilter,
    TrackFilter,
    TrackIdFilter,
    TrackInPlaylistFilter,
    TrackQuery,
    TrackSortField,
    YearTrackFilter,
)


@dataclass(slots=True)
class TrackQueryPlan:
    predicates: list[ColumnElement[bool]]
    regex_filters: list[RegexTrackFilter]
    order_by: list[Any]
    limit: int | None


def _suffix(column: InstrumentedAttribute[str], suffix: str) -> ColumnElement[bool]:
    length = func.length(column)
    return or_(
        column == suffix,
        and_(
            length > len(suffix),
            func.substr(column, length - len(suffix) + 1, len(suffix)) == suffix,
            func.substr(column, length - len(suffix), 1) == "/",
        ),
    )


def _regex_column(target: RegexTarget) -> InstrumentedAttribute[str | None]:
    match target:
        case RegexTarget.FILENAME:
            return TrackRow.filename
        case RegexTarget.ARTIST:
            return TrackRow.artist
        case RegexTarget.TITLE:
            return TrackRow.title
        case RegexTarget.ALBUM:
            return TrackRow.album
        case RegexTarget.RAW_PATH:
            raise AssertionError("raw path is resolved through track_locations")
    raise UnsupportedTrackFilterError(f"unsupported regex target: {target}")


def _sort_expression(item: SortTracksFilter) -> Any:
    match item.field:
        case TrackSortField.FILENAME:
            column: Any = TrackRow.filename
        case TrackSortField.DURATION:
            column = TrackRow.duration
        case TrackSortField.ARTIST:
            column = func.coalesce(TrackRow.artist, "")
        case TrackSortField.TITLE:
            column = func.coalesce(TrackRow.title, "")
        case _:
            raise UnsupportedTrackFilterError(f"unsupported track sort field: {item.field}")
    return column.desc() if item.order == SortOrder.DESCENDING else column.asc()


def _location_exists(*predicates: ColumnElement[bool]) -> ColumnElement[bool]:
    statement = select(TrackLocationRow.track_id).where(
        TrackLocationRow.track_id == TrackRow.track_id,
        *predicates,
    )
    return exists(statement.correlate(TrackRow))


def _predicate(item: TrackFilter, resolver: LocationResolverProtocol | None) -> ColumnElement[bool]:
    if isinstance(item, TrackIdFilter):
        return TrackRow.track_id == item.track_id.value
    if isinstance(item, AfterTrackIdFilter):
        return TrackRow.track_id > item.track_id.value
    if isinstance(item, DeviceTrackFilter):
        return _location_exists(TrackLocationRow.device_id == item.device_id.value)
    if isinstance(item, TextTrackFilter):
        needle = item.text.strip().casefold()
        return or_(
            func.instr(TrackRow.artist_fold, needle) > 0,
            func.instr(TrackRow.title_fold, needle) > 0,
            func.instr(TrackRow.album_fold, needle) > 0,
            func.instr(TrackRow.filename_fold, needle) > 0,
        )
    if isinstance(item, DurationTrackFilter):
        return TrackRow.duration == item.duration
    if isinstance(item, FilenameTrackFilter):
        return TrackRow.filename_fold == item.name.casefold()
    if isinstance(item, TagTrackFilter):
        parts: list[ColumnElement[bool]] = []
        if item.artist is not None:
            parts.append(TrackRow.artist_fold == item.artist.casefold())
        if item.title is not None:
            parts.append(TrackRow.title_fold == item.title.casefold())
        if item.album is not None:
            parts.append(TrackRow.album_fold == item.album.casefold())
        return and_(*parts)
    if isinstance(item, YearTrackFilter):
        return TrackRow.year == item.year
    if isinstance(item, FormatTrackFilter):
        return TrackRow.format == item.format.value
    if isinstance(item, DeviceTrackLocationFilter):
        keys = location_keys(item.path)
        return _location_exists(
            TrackLocationRow.device_id == item.path.device_id.value,
            TrackLocationRow.path_key == keys.path_key,
        )
    if isinstance(item, RelativeTrackLocationFilter):
        path_parts = item.path.value.parts
        if not path_parts:
            raise UnsupportedTrackFilterError("relative location filter must not be empty")
        relative_raw = "/".join(path_parts)
        relative_folded = relative_raw.casefold()
        return _location_exists(
            or_(
                and_(
                    TrackLocationRow.platform == POSIX,
                    _suffix(TrackLocationRow.path_key_raw, relative_raw),
                ),
                and_(
                    TrackLocationRow.platform == WINDOWS,
                    _suffix(TrackLocationRow.path_key_folded, relative_folded),
                ),
            )
        )
    if isinstance(item, CanonicalTrackLocationFilter):
        if resolver is None:
            raise UnsupportedTrackFilterError("canonical location filter requires a location resolver")
        locations = resolver.locations_for(item.path)
        if not locations:
            return false()
        pairs = [
            and_(
                TrackLocationRow.device_id == location.device_id.value,
                TrackLocationRow.path_key == location_keys(location).path_key,
            )
            for location in locations
        ]
        return _location_exists(or_(*pairs))
    if isinstance(item, TrackInPlaylistFilter):
        statement = (
            select(PlaylistEntryRow.playlist_id)
            .join(PlaylistRow, PlaylistRow.id == PlaylistEntryRow.playlist_id)
            .where(
                PlaylistEntryRow.track_id == TrackRow.track_id,
                PlaylistRow.playlist_id.in_([playlist.value for playlist in item.playlist_ids]),
            )
        )
        return exists(statement.correlate(TrackRow))
    raise UnsupportedTrackFilterError(f"unsupported track filter: {type(item).__name__}")


def build_track_plan(query: TrackQuery, resolver: LocationResolverProtocol | None) -> TrackQueryPlan:
    """Translate a validated query; regex filters are executed separately."""
    predicates: list[ColumnElement[bool]] = []
    regex_filters: list[RegexTrackFilter] = []
    order_by: list[Any] = []
    limit: int | None = None
    for item in query.filters:
        if isinstance(item, RegexTrackFilter):
            regex_filters.append(item)
        elif isinstance(item, SortTracksFilter):
            order_by.append(_sort_expression(item))
        elif isinstance(item, LimitTrackFilter):
            limit = item.limit
        else:
            predicates.append(_predicate(item, resolver))
    if not query.include_deleted:
        predicates.append(TrackRow.is_deleted.is_(False))
    order_by.append(TrackRow.track_id.asc())
    return TrackQueryPlan(predicates=predicates, regex_filters=regex_filters, order_by=order_by, limit=limit)


def regex_candidate_select(
    regex_filter: RegexTrackFilter,
    predicates: Sequence[ColumnElement[bool]],
) -> Any:
    """Select surrogate ids and the searched values before Python regex evaluation."""
    if regex_filter.target is RegexTarget.RAW_PATH:
        statement = (
            select(TrackRow.id, TrackLocationRow.raw_path)
            .join(TrackLocationRow, TrackLocationRow.track_id == TrackRow.track_id)
            .where(*predicates)
            .distinct()
        )
        return statement
    column = _regex_column(regex_filter.target)
    return select(TrackRow.id, column).where(*predicates, column.is_not(None)).distinct()
