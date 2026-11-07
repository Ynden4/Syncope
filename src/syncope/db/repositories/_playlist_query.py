"""Translation of `PlaylistQuery` criteria into SQLAlchemy expressions."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, and_, exists, func, select

from syncope.db._paths import location_keys
from syncope.db.errors import UnsupportedTrackFilterError
from syncope.db.models.playlists import PlaylistEntryRow, PlaylistRow
from syncope.domain.playlists.filters import (
    FormatPlaylistFilter,
    NamePlaylistFilter,
    PlaylistFilter,
    PlaylistLocationFilter,
    PlaylistQuery,
    PlaylistsContainingTrackFilter,
    PlaylistSortField,
    RegexPlaylistFilter,
    SortPlaylistsFilter,
    TrackCountPlaylistFilter,
)
from syncope.domain.sorting import SortOrder


@dataclass(slots=True)
class PlaylistQueryPlan:
    predicates: list[ColumnElement[bool]]
    regex_filters: list[RegexPlaylistFilter]
    order_by: list[Any]


def track_count_expression() -> ColumnElement[int]:
    return (
        select(func.count(PlaylistEntryRow.position))
        .where(PlaylistEntryRow.playlist_id == PlaylistRow.id)
        .correlate(PlaylistRow)
        .scalar_subquery()
    )


def _predicate(item: PlaylistFilter) -> ColumnElement[bool]:
    if isinstance(item, NamePlaylistFilter):
        return PlaylistRow.name_fold == item.name.casefold()
    if isinstance(item, FormatPlaylistFilter):
        return PlaylistRow.format == item.format.value
    if isinstance(item, TrackCountPlaylistFilter):
        parts: list[ColumnElement[bool]] = []
        count = track_count_expression()
        if item.min_tracks is not None:
            parts.append(count >= item.min_tracks)
        if item.max_tracks is not None:
            parts.append(count <= item.max_tracks)
        return and_(*parts)
    if isinstance(item, PlaylistLocationFilter):
        keys = location_keys(item.location)
        return and_(
            PlaylistRow.device_id == item.location.device_id.value,
            PlaylistRow.location_key == keys.path_key,
        )
    if isinstance(item, PlaylistsContainingTrackFilter):
        statement = select(PlaylistEntryRow.playlist_id).where(
            PlaylistEntryRow.playlist_id == PlaylistRow.id,
            PlaylistEntryRow.track_id == item.track_id.value,
        )
        return exists(statement.correlate(PlaylistRow))
    raise UnsupportedTrackFilterError(f"unsupported playlist filter: {type(item).__name__}")


def _sort_expression(item: SortPlaylistsFilter) -> Any:
    match item.field:
        case PlaylistSortField.NAME:
            column: Any = PlaylistRow.name
        case PlaylistSortField.FILENAME:
            column = PlaylistRow.filename
        case PlaylistSortField.FORMAT:
            column = PlaylistRow.format
        case PlaylistSortField.TRACK_COUNT:
            column = track_count_expression()
        case _:
            raise UnsupportedTrackFilterError(f"unsupported playlist sort field: {item.field}")
    return column.desc() if item.order == SortOrder.DESCENDING else column.asc()


def build_playlist_plan(query: PlaylistQuery) -> PlaylistQueryPlan:
    predicates: list[ColumnElement[bool]] = []
    regex_filters: list[RegexPlaylistFilter] = []
    order_by: list[Any] = []
    for item in query.filters:
        if isinstance(item, RegexPlaylistFilter):
            regex_filters.append(item)
        elif isinstance(item, SortPlaylistsFilter):
            order_by.append(_sort_expression(item))
        else:
            predicates.append(_predicate(item))
    order_by.extend(
        [
            PlaylistRow.device_id.asc(),
            PlaylistRow.location_key.asc(),
            PlaylistRow.playlist_id.asc(),
        ]
    )
    return PlaylistQueryPlan(predicates=predicates, regex_filters=regex_filters, order_by=order_by)


def regex_candidate_select(
    regex_filter: RegexPlaylistFilter,
    predicates: Sequence[ColumnElement[bool]],
) -> Any:
    return select(PlaylistRow.id, PlaylistRow.name).where(*predicates).distinct()
