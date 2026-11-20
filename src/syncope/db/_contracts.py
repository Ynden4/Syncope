"""Static checks that concrete adapters satisfy the domain ports (ADR-0018)."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from syncope.application.catalog.ports import CatalogRepositoryProtocol
    from syncope.application.playlists.ports import PlaylistReadRepositoryProtocol
    from syncope.db.repositories._regex import SubprocessRegexExecutor
    from syncope.db.repositories.catalog import SqlCatalogRepository
    from syncope.db.repositories.playlists import SqlPlaylistRepository
    from syncope.db.repositories.protocols import LocationResolverProtocol, RegexExecutorProtocol
    from syncope.db.repositories.resolver import DeviceLocationResolver
    from syncope.db.repositories.tracks import SqlTrackRepository
    from syncope.db.unit_of_work import SqlUnitOfWork
    from syncope.domain.persistence import UnitOfWorkProtocol
    from syncope.domain.playlists.protocols import PlaylistRepositoryProtocol
    from syncope.domain.tracks.protocols import TrackRepositoryProtocol

    def _track_repository(repository: SqlTrackRepository) -> TrackRepositoryProtocol:
        return repository

    def _catalog_repository(repository: SqlCatalogRepository) -> CatalogRepositoryProtocol:
        return repository

    def _playlist_repository(repository: SqlPlaylistRepository) -> PlaylistRepositoryProtocol:
        return repository

    def _playlist_read_repository(repository: SqlPlaylistRepository) -> PlaylistReadRepositoryProtocol:
        return repository

    def _unit_of_work(unit: SqlUnitOfWork) -> UnitOfWorkProtocol:
        return unit

    def _location_resolver(resolver: DeviceLocationResolver) -> LocationResolverProtocol:
        return resolver

    def _regex_executor(executor: SubprocessRegexExecutor) -> RegexExecutorProtocol:
        return executor
