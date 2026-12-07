"""SQL implementation of `PlaylistRepositoryProtocol` (ADR-0018, ADR-0020)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

from sqlalchemy import Table, and_, bindparam, delete, insert, or_, select, tuple_, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from syncope.application.dto.playlists import (
    PlaylistCursor,
    PlaylistDetails,
    PlaylistEntryView,
    PlaylistHeader,
    PlaylistPage,
)
from syncope.db._paths import location_keys
from syncope.db.errors import (
    DuplicatePlaylistError,
    MissingTrackReferenceError,
    PlaylistLocationConflictError,
    PlaylistNotFoundError,
    RegexWorkerError,
)
from syncope.db.mappers.playlists import (
    playlist_entry_rows,
    playlist_scalar_values,
    playlist_to_domain,
    playlist_to_row,
)
from syncope.db.models.playlists import PlaylistEntryRow, PlaylistRow
from syncope.db.models.tracks import TrackRow
from syncope.db.repositories._chunks import chunks
from syncope.db.repositories._integrity import raise_mapped
from syncope.db.repositories._playlist_query import (
    build_playlist_plan,
    regex_candidate_select,
    track_count_expression,
)
from syncope.db.repositories._regex import REGEX_IDS_TABLE, SubprocessRegexExecutor, replace_regex_ids
from syncope.db.repositories.protocols import RegexExecutorProtocol
from syncope.domain.devices.models import DeviceId, android_path_forms
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.filters import PlaylistQuery, RegexPlaylistFilter
from syncope.domain.playlists.models import Playlist, PlaylistFormat, PlaylistId
from syncope.domain.tracks.models import TrackId

_PLAYLISTS = cast(Table, PlaylistRow.__table__)
_PLAYLIST_ENTRIES = cast(Table, PlaylistEntryRow.__table__)


class SqlPlaylistRepository:
    """Translate playlist queries and mutations into one shared AsyncSession."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        regex_executor: RegexExecutorProtocol | None = None,
    ) -> None:
        self._session = session
        self._regex_executor = regex_executor if regex_executor is not None else SubprocessRegexExecutor()

    async def find(self, query: PlaylistQuery) -> Sequence[Playlist]:
        plan = build_playlist_plan(query)
        try:
            if plan.regex_filters:
                await self._apply_regex_filters(plan.regex_filters, plan.predicates)
            statement = (
                select(PlaylistRow)
                .options(
                    selectinload(PlaylistRow.entries)
                    .selectinload(PlaylistEntryRow.track)
                    .selectinload(TrackRow.locations)
                )
                .execution_options(populate_existing=True)
            )
            if plan.regex_filters:
                statement = statement.join(REGEX_IDS_TABLE, REGEX_IDS_TABLE.c.id == PlaylistRow.id)
            if plan.predicates:
                statement = statement.where(*plan.predicates)
            statement = statement.order_by(*plan.order_by)
            rows = (await self._session.execute(statement)).scalars().all()
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="find playlists")
        return [playlist_to_domain(row) for row in rows]

    async def find_id_by_location(self, location: DeviceLocation) -> PlaylistId | None:
        """Look up the stable identity of the copy at one physical location."""
        keys = location_keys(location)
        try:
            result = await self._session.execute(
                select(PlaylistRow.playlist_id)
                .where(
                    PlaylistRow.device_id == location.device_id.value,
                    PlaylistRow.location_key == keys.path_key,
                )
                .limit(1)
            )
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="find playlist by location")
        value = result.scalar_one_or_none()
        return None if value is None else PlaylistId(value)

    async def list_page(
        self,
        *,
        device_id: DeviceId | None,
        limit: int,
        cursor: PlaylistCursor | None,
    ) -> PlaylistPage:
        """Stable PlaylistId ASC pagination with a SQL track count per copy."""
        statement = select(
            PlaylistRow.playlist_id,
            PlaylistRow.device_id,
            PlaylistRow.name,
            PlaylistRow.filename,
            PlaylistRow.format,
            PlaylistRow.raw_path,
            PlaylistRow.relative_path,
            track_count_expression(),
        )
        if device_id is not None:
            statement = statement.where(PlaylistRow.device_id == device_id.value)
        if cursor is not None:
            statement = statement.where(PlaylistRow.playlist_id > cursor.playlist_id.value)
        statement = statement.order_by(PlaylistRow.playlist_id.asc()).limit(limit + 1)
        try:
            rows = (await self._session.execute(statement)).all()
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="list playlists")
        headers = [
            PlaylistHeader(
                playlist_id=PlaylistId(row[0]),
                device_id=DeviceId(row[1]),
                name=row[2],
                filename=row[3],
                format=PlaylistFormat(row[4]),
                raw_path=row[5],
                relative_path=row[6],
                track_count=int(row[7] or 0),
            )
            for row in rows[:limit]
        ]
        next_cursor = None
        if len(rows) > limit and headers:
            next_cursor = PlaylistCursor(playlist_id=headers[-1].playlist_id)
        return PlaylistPage(items=tuple(headers), next_cursor=next_cursor)

    async def get_details(self, playlist_id: PlaylistId) -> PlaylistDetails | None:
        """One header plus ordered `(position, track_id)` entries."""
        header_statement = (
            select(
                PlaylistRow.id,
                PlaylistRow.playlist_id,
                PlaylistRow.device_id,
                PlaylistRow.name,
                PlaylistRow.filename,
                PlaylistRow.format,
                PlaylistRow.raw_path,
                PlaylistRow.relative_path,
            )
            .where(PlaylistRow.playlist_id == playlist_id.value)
            .limit(1)
        )
        try:
            row = (await self._session.execute(header_statement)).first()
            if row is None:
                return None
            entries = (
                await self._session.execute(
                    select(PlaylistEntryRow.position, PlaylistEntryRow.track_id)
                    .where(PlaylistEntryRow.playlist_id == row[0])
                    .order_by(PlaylistEntryRow.position.asc())
                )
            ).all()
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="get playlist details")
        views = tuple(PlaylistEntryView(position=item[0], track_id=TrackId(item[1])) for item in entries)
        header = PlaylistHeader(
            playlist_id=PlaylistId(row[1]),
            device_id=DeviceId(row[2]),
            name=row[3],
            filename=row[4],
            format=PlaylistFormat(row[5]),
            raw_path=row[6],
            relative_path=row[7],
            track_count=len(views),
        )
        return PlaylistDetails(header=header, entries=views)

    async def track_ids_referenced_outside(
        self,
        track_ids: Sequence[TrackId],
        *,
        excluded_locations: Sequence[tuple[str, str]] = (),
    ) -> frozenset[str]:
        """Track ids with entries in any playlist except the selected copies.

        `excluded_locations` holds `(device_id, path_key)` of the selected
        playlist pair. A reference in any other managed playlist preserves the
        track row in a full-sync deletion plan.
        """
        identities = [track_id.value for track_id in track_ids]
        if not identities:
            return frozenset()
        excluded = sorted(set(excluded_locations))
        found: set[str] = set()
        for chunk in chunks(identities):
            statement = (
                select(PlaylistEntryRow.track_id)
                .join(PlaylistRow, PlaylistEntryRow.playlist_id == PlaylistRow.id)
                .where(PlaylistEntryRow.track_id.in_(list(chunk)))
            )
            if excluded:
                statement = statement.where(tuple_(PlaylistRow.device_id, PlaylistRow.location_key).not_in(excluded))
            try:
                result = await self._session.execute(statement)
            except SQLAlchemyError as exc:
                raise_mapped(exc, operation="find playlist references")
            found.update(result.scalars().all())
        return frozenset(found)

    async def track_ids_referenced_in(
        self,
        track_ids: Sequence[TrackId],
        *,
        locations: Sequence[tuple[str, str]],
    ) -> frozenset[str]:
        """Track ids referenced by exactly the selected managed playlist copies."""
        identities = [track_id.value for track_id in track_ids]
        selected = sorted(set(locations))
        if not identities or not selected:
            return frozenset()
        found: set[str] = set()
        for chunk in chunks(identities):
            statement = (
                select(PlaylistEntryRow.track_id)
                .join(PlaylistRow, PlaylistEntryRow.playlist_id == PlaylistRow.id)
                .where(
                    PlaylistEntryRow.track_id.in_(list(chunk)),
                    tuple_(PlaylistRow.device_id, PlaylistRow.location_key).in_(selected),
                )
            )
            try:
                result = await self._session.execute(statement)
            except SQLAlchemyError as exc:
                raise_mapped(exc, operation="find playlist references")
            found.update(result.scalars().all())
        return frozenset(found)

    async def reassign_track_references(
        self,
        source_track_id: TrackId,
        target_track_id: TrackId,
    ) -> int:
        """Move playlist entry references from a stale owner to the copied track."""
        if source_track_id == target_track_id:
            return 0
        try:
            result = await self._session.execute(
                update(PlaylistEntryRow)
                .where(PlaylistEntryRow.track_id == source_track_id.value)
                .values(track_id=target_track_id.value)
                .execution_options(synchronize_session=False)
            )
            await self._session.flush()
            return int(cast(CursorResult[Any], result).rowcount or 0)
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="reassign playlist references")

    async def add_playlists(self, playlists: Sequence[Playlist]) -> None:
        items = tuple(playlists)
        if not items:
            return
        identities = [playlist.playlist_id.value for playlist in items]
        if len(identities) != len(set(identities)):
            raise DuplicatePlaylistError("duplicate playlist ids in the add batch")
        self._check_batch_locations(items)
        try:
            await self._session.flush()
            existing = await self._existing_ids(identities)
            if existing:
                raise DuplicatePlaylistError(f"playlist id already exists: {sorted(existing)[0]}")
            await self._require_tracks(self._track_ids(items))
            await self._check_location_conflicts(items, ignored=set())
            rows = [playlist_to_row(playlist) for playlist in items]
            self._session.add_all(rows)
            await self._session.flush()
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="add playlists")

    async def save_playlists(self, playlists: Sequence[Playlist]) -> None:
        items = tuple(playlists)
        if not items:
            return
        identities = [playlist.playlist_id.value for playlist in items]
        if len(identities) != len(set(identities)):
            raise DuplicatePlaylistError("duplicate playlist ids in the save batch")
        self._check_batch_locations(items)
        try:
            await self._session.flush()
            existing = await self._existing_ids(identities)
            missing = [identity for identity in identities if identity not in existing]
            if missing:
                raise PlaylistNotFoundError(f"playlists not found: {', '.join(missing)}")
            await self._require_tracks(self._track_ids(items))
            await self._check_location_conflicts(items, ignored=set(identities))
            values = [
                {"b_playlist_id": playlist.playlist_id.value, **playlist_scalar_values(playlist)} for playlist in items
            ]
            for value_chunk in chunks(values):
                await self._session.execute(
                    update(_PLAYLISTS).where(_PLAYLISTS.c.playlist_id == bindparam("b_playlist_id")),
                    list(value_chunk),
                )
            primary_keys = await self._primary_key_map(identities)
            playlist_pks = [primary_keys[identity] for identity in identities]
            for pk_chunk in chunks(playlist_pks):
                await self._session.execute(
                    delete(_PLAYLIST_ENTRIES).where(_PLAYLIST_ENTRIES.c.playlist_id.in_(list(pk_chunk)))
                )
            entries = [
                {
                    "playlist_id": primary_keys[playlist.playlist_id.value],
                    "position": entry.position,
                    "track_id": entry.track_id,
                }
                for playlist in items
                for entry in playlist_entry_rows(playlist)
            ]
            for entry_chunk in chunks(entries):
                await self._session.execute(insert(_PLAYLIST_ENTRIES), list(entry_chunk))
            await self._session.flush()
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="save playlists")

    async def remove_playlists(self, playlist_ids: Sequence[PlaylistId]) -> None:
        identities = list(dict.fromkeys(playlist_id.value for playlist_id in playlist_ids))
        if not identities:
            return
        try:
            await self._session.flush()
            for id_chunk in chunks(identities):
                await self._session.execute(delete(_PLAYLISTS).where(_PLAYLISTS.c.playlist_id.in_(list(id_chunk))))
            await self._session.flush()
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="remove playlists")

    async def remove_playlist_locations(self, locations: Sequence[DeviceLocation]) -> int:
        """Delete catalog playlists whose copy occupied any sealed location.

        Android primary-storage aliases are matched as one physical identity.
        """
        if not locations:
            return 0
        predicates = []
        for location in locations:
            keys = {
                location_keys(DeviceLocation(location.device_id, form)).path_key
                for form in android_path_forms(location.raw_path)
            }
            predicates.append(
                and_(
                    PlaylistRow.device_id == location.device_id.value,
                    PlaylistRow.location_key.in_(list(keys)),
                )
            )
        try:
            await self._session.flush()
            result = cast(CursorResult[Any], await self._session.execute(delete(_PLAYLISTS).where(or_(*predicates))))
            await self._session.flush()
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="remove playlist locations")
        return max(int(result.rowcount or 0), 0)

    async def _apply_regex_filters(
        self,
        filters: Sequence[RegexPlaylistFilter],
        predicates: Sequence[Any],
    ) -> None:
        for index, regex_filter in enumerate(filters):
            statement = regex_candidate_select(regex_filter, predicates)
            if index:
                statement = statement.join(REGEX_IDS_TABLE, REGEX_IDS_TABLE.c.id == PlaylistRow.id)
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
            for (playlist_pk, _), is_match in zip(pairs, matched, strict=True):
                if is_match and playlist_pk not in seen:
                    seen.add(playlist_pk)
                    selected.append(playlist_pk)
            await replace_regex_ids(self._session, selected)
            if not selected:
                break

    @staticmethod
    def _track_ids(playlists: Sequence[Playlist]) -> list[str]:
        return list(dict.fromkeys(track.track_id.value for playlist in playlists for track in playlist.tracks))

    @staticmethod
    def _check_batch_locations(playlists: Sequence[Playlist]) -> None:
        seen: dict[tuple[str, str], str] = {}
        for playlist in playlists:
            keys = location_keys(playlist.location)
            identity = (playlist.location.device_id.value, keys.path_key)
            owner = seen.get(identity)
            if owner is not None and owner != playlist.playlist_id.value:
                raise PlaylistLocationConflictError(
                    f"location {identity[0]}:{identity[1]} is used by several playlists in the batch"
                )
            seen[identity] = playlist.playlist_id.value

    async def _require_tracks(self, track_ids: Sequence[str]) -> None:
        existing: set[str] = set()
        for chunk in chunks(list(track_ids)):
            result = await self._session.execute(select(TrackRow.track_id).where(TrackRow.track_id.in_(list(chunk))))
            existing.update(result.scalars().all())
        missing = [track_id for track_id in track_ids if track_id not in existing]
        if missing:
            raise MissingTrackReferenceError(f"tracks not found: {', '.join(missing)}")

    async def _check_location_conflicts(self, playlists: Sequence[Playlist], *, ignored: set[str]) -> None:
        identities = list(
            dict.fromkeys(
                (playlist.location.device_id.value, location_keys(playlist.location).path_key) for playlist in playlists
            )
        )
        owners: dict[tuple[str, str], str] = {}
        for chunk in chunks(identities):
            result = await self._session.execute(
                select(PlaylistRow.playlist_id, PlaylistRow.device_id, PlaylistRow.location_key).where(
                    tuple_(PlaylistRow.device_id, PlaylistRow.location_key).in_(list(chunk))
                )
            )
            for playlist_id, device_id, location_key in result.all():
                owners[(device_id, location_key)] = playlist_id
        for playlist in playlists:
            keys = location_keys(playlist.location)
            identity = (playlist.location.device_id.value, keys.path_key)
            owner = owners.get(identity)
            if owner is not None and owner not in ignored and owner != playlist.playlist_id.value:
                raise PlaylistLocationConflictError(
                    f"location {identity[0]}:{identity[1]} is already used by playlist {owner}"
                )

    async def _existing_ids(self, identities: Sequence[str]) -> set[str]:
        existing: set[str] = set()
        for chunk in chunks(identities):
            result = await self._session.execute(
                select(PlaylistRow.playlist_id).where(PlaylistRow.playlist_id.in_(list(chunk)))
            )
            existing.update(result.scalars().all())
        return existing

    async def _primary_key_map(self, identities: Sequence[str]) -> dict[str, int]:
        mapping: dict[str, int] = {}
        for chunk in chunks(identities):
            result = await self._session.execute(
                select(PlaylistRow.playlist_id, PlaylistRow.id).where(PlaylistRow.playlist_id.in_(list(chunk)))
            )
            mapping.update(dict(result.all()))
        return mapping
