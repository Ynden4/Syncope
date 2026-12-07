"""UnitOfWork over one AsyncSession (ADR-0020)."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Self

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from syncope.db.errors import DatabaseTransactionError, UnitOfWorkStateError
from syncope.db.repositories.catalog import SqlCatalogRepository
from syncope.db.repositories.deletion import SqlDeletionRepository
from syncope.db.repositories.full_sync import SqlFullSyncRepository
from syncope.db.repositories.matching import SqlMatchingReadRepository
from syncope.db.repositories.playlist_discovery import SqlPlaylistDiscoveryRepository
from syncope.db.repositories.playlist_sync import SqlPlaylistSyncRepository
from syncope.db.repositories.playlists import SqlPlaylistRepository
from syncope.db.repositories.protocols import LocationResolverProtocol, RegexExecutorProtocol
from syncope.db.repositories.sync import SqlSyncPlanRepository
from syncope.db.repositories.tasks import SqlTaskJournalRepository
from syncope.db.repositories.tracks import SqlTrackRepository
from syncope.domain.playlists.protocols import PlaylistRepositoryProtocol
from syncope.domain.tracks.protocols import TrackRepositoryProtocol

if TYPE_CHECKING:
    from syncope.application.catalog.ports import CatalogRepositoryProtocol
    from syncope.application.catalog_sync.ports import SyncPlanRepositoryProtocol
    from syncope.application.deletion.ports import DeletionRepositoryProtocol
    from syncope.application.full_sync.ports import FullSyncRepositoryProtocol
    from syncope.application.matching.ports import MatchingReadRepositoryProtocol
    from syncope.application.playlists.ports import PlaylistReadRepositoryProtocol
    from syncope.application.playlists.sync.models import PlaylistSyncRepositoryProtocol
    from syncope.application.playlists.sync.ports import PlaylistDiscoveryRepositoryProtocol
    from syncope.application.tasks.ports import TaskJournalProtocol


class SqlUnitOfWork:
    """One transaction shared by all repositories; commit is always explicit."""

    tracks: TrackRepositoryProtocol
    playlists: PlaylistRepositoryProtocol
    playlist_reads: PlaylistReadRepositoryProtocol
    matching_reads: MatchingReadRepositoryProtocol
    tasks: TaskJournalProtocol
    sync: SyncPlanRepositoryProtocol
    deletion: DeletionRepositoryProtocol
    playlist_sync: PlaylistSyncRepositoryProtocol
    playlist_discovery: PlaylistDiscoveryRepositoryProtocol
    catalog: CatalogRepositoryProtocol
    full_sync: FullSyncRepositoryProtocol

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        location_resolver: LocationResolverProtocol | None = None,
        regex_executor: RegexExecutorProtocol | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._location_resolver = location_resolver
        self._regex_executor = regex_executor
        self._session: AsyncSession | None = None
        self._committed = False

    async def __aenter__(self) -> Self:
        if self._session is not None:
            raise UnitOfWorkStateError("unit of work is already active")
        session = self._session_factory()
        self._session = session
        self._committed = False
        try:
            self.tracks = SqlTrackRepository(
                session,
                location_resolver=self._location_resolver,
                regex_executor=self._regex_executor,
            )
            playlist_repository = SqlPlaylistRepository(session, regex_executor=self._regex_executor)
            self.playlists = playlist_repository
            self.playlist_reads = playlist_repository
            self.matching_reads = SqlMatchingReadRepository(session)
            self.tasks = SqlTaskJournalRepository(session)
            self.sync = SqlSyncPlanRepository(session)
            self.deletion = SqlDeletionRepository(session)
            self.playlist_sync = SqlPlaylistSyncRepository(session)
            self.playlist_discovery = SqlPlaylistDiscoveryRepository(session)
            self.catalog = SqlCatalogRepository(session)
            self.full_sync = SqlFullSyncRepository(session)
        except BaseException:
            self._session = None
            with contextlib.suppress(BaseException):
                await session.close()
            raise
        return self

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None:
        session = self._session
        if session is None:
            return
        committed = self._committed
        self._session = None
        self._committed = False
        cleanup_error: BaseException | None = None
        if exc_type is not None or not committed:
            try:
                await session.rollback()
            except BaseException as error:
                cleanup_error = error
        try:
            await session.close()
        except BaseException as error:
            if cleanup_error is None:
                cleanup_error = error
        if exc_type is None and cleanup_error is not None:
            raise cleanup_error

    async def begin_read(self) -> None:
        """Start an explicit read transaction so both matching sides share one snapshot.

        SQLite does not begin a transaction for a plain SELECT in legacy
        transaction mode, so a later external commit would otherwise become
        visible to the second side.
        """
        session = self._session
        if session is None:
            raise UnitOfWorkStateError("begin_read requires an active unit of work")
        connection = await session.connection()
        await connection.exec_driver_sql("BEGIN")

    async def commit(self) -> None:
        """Commit the shared transaction; on failure roll back and re-raise."""
        session = self._session
        if session is None:
            raise UnitOfWorkStateError("commit requires an active unit of work")
        try:
            await session.commit()
        except SQLAlchemyError as exc:
            await self._safe_rollback(session)
            raise DatabaseTransactionError(f"cannot commit transaction: {exc}") from exc
        except BaseException:
            await self._safe_rollback(session)
            raise
        self._committed = True

    async def rollback(self) -> None:
        """Discard pending changes; safe to call repeatedly."""
        session = self._session
        if session is None:
            return
        try:
            await session.rollback()
        except SQLAlchemyError as exc:
            raise DatabaseTransactionError(f"cannot roll back transaction: {exc}") from exc

    @staticmethod
    async def _safe_rollback(session: AsyncSession) -> None:
        with contextlib.suppress(BaseException):
            await session.rollback()
