"""Composition root and lifecycle for the CLI (ADR-0026).

Order: load frozen config/options -> logging -> Database + schema check -> for
execution only: OS lock + recovery -> registry/factories/manager -> command ->
shutdown workers -> release the lock -> close Database and logging.

Read-only commands never acquire the executor lock and never run recovery, so
they can observe a live task owned by another process.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import cast

from syncope.application.catalog.ports import (
    CatalogFileReaderProtocol,
    CatalogReaderFactory,
    CatalogUnitOfWorkFactory,
)
from syncope.application.catalog.service import CatalogService
from syncope.application.catalog_sync.executor import SyncExecutor
from syncope.application.catalog_sync.task_executor import SyncTaskExecutor
from syncope.application.deletion.planner import DeletionPlanner
from syncope.application.deletion.service import DeletionService
from syncope.application.devices.ports import (
    DeviceRegistryProtocol,
    DeviceTransportProviderProtocol,
    TransportLeaseProtocol,
)
from syncope.application.devices.service import DeviceCatalogService
from syncope.application.dto.devices import DeviceEntry
from syncope.application.errors import DeviceNotRunnableError, ExecutorBusyError, UnknownDeviceError
from syncope.application.full_sync.deletion_planner import FullSyncDeletionPlanner
from syncope.application.full_sync.planner import FullSyncPlanner
from syncope.application.full_sync.ports import FullSyncUoWFactoryProtocol
from syncope.application.full_sync.service import FullSyncTaskService
from syncope.application.matching.service import MatchingService
from syncope.application.playlists.ports import (
    PlaylistFileReaderProtocol,
    PlaylistReaderFactory,
    PlaylistUnitOfWorkFactory,
)
from syncope.application.playlists.service import PlaylistService
from syncope.application.playlists.sync.reads import PlaylistSyncUnitOfWorkFactory
from syncope.application.playlists.sync.service import PlaylistSyncService
from syncope.application.playlists.sync.writer import PublisherFactory
from syncope.application.settings.pairs import DirectoryPairs
from syncope.application.tasks.manager import TaskManager
from syncope.application.tasks.ports import TaskUnitOfWorkFactory
from syncope.bootstrap.playlist_sync import build_playlist_sync_stack
from syncope.bootstrap.playlist_sync import publisher_factory as default_playlist_publisher_factory
from syncope.bootstrap.registry import YamlDeviceRegistry
from syncope.bootstrap.transports import ConfigTransportProvider
from syncope.config import (
    AppConfig,
    ConfigStore,
    DatabaseOptions,
    DirectoryPairsConfig,
    PlaylistPairStore,
    catalog_policy,
    database_options,
    default_config_path,
    load_directory_pairs,
    logging_options,
    playlist_policy,
    runtime_paths,
    sync_topology,
    to_deletion_planning_settings,
    to_directory_pairs,
    to_full_sync_settings,
    to_matching_settings,
    to_playlist_sync_settings,
)
from syncope.config.errors import ConfigValidationError
from syncope.config.loader import infer_base_dir
from syncope.db import Database, verify_schema
from syncope.domain.catalog.models import AndroidMetadataMode
from syncope.domain.devices.models import DeviceId, DeviceKind
from syncope.domain.devices.ports import BaseDevice
from syncope.infra.cache.sync_workspace import CatalogSyncWorkspace
from syncope.infra.cache.workspace import PLAYLIST_RUN_PREFIX, cleanup_orphan_runs, ensure_outside_roots
from syncope.infra.proc.ownership import FileExecutorOwnership, InProcessExecutorOwnership, lock_path_for_url
from syncope.logging import LoggingRuntime, start_logging

logger = logging.getLogger(__name__)


class _EmptyRegistry(DeviceRegistryProtocol):
    """Registry placeholder for history commands that do not need YAML devices."""

    def list(self) -> tuple[DeviceEntry, ...]:
        return ()

    def get(self, device_id: DeviceId) -> DeviceEntry:
        raise UnknownDeviceError(f"unknown device id: {device_id.value!r}")


class _NoTransports(DeviceTransportProviderProtocol):
    """Transport placeholder for history commands."""

    def unavailable_reason(self, entry: DeviceEntry) -> str | None:
        return "transports are unavailable for read-only history commands"

    async def acquire(self, entry: DeviceEntry) -> TransportLeaseProtocol:
        raise DeviceNotRunnableError("transports are unavailable for read-only history commands")


@dataclass(slots=True)
class CliRuntime:
    """Everything a CLI command needs, with an explicit shutdown order."""

    manager: TaskManager
    device_catalog: DeviceCatalogService
    music_catalog: CatalogService
    playlists: PlaylistService
    matching: MatchingService
    sync: SyncTaskExecutor | None
    playlist_sync: PlaylistSyncService | None
    full_sync_planner: FullSyncPlanner | None
    full_sync: FullSyncTaskService | None
    deletion: DeletionService | None
    database: Database
    base_dir: Path
    config_path: Path
    config: AppConfig


@asynccontextmanager
async def open_runtime(
    *,
    execute: bool = False,
    with_devices: bool = True,
    with_playlist_sync: bool = False,
    with_full_sync: bool = False,
    with_deletion: bool = False,
    config_path: str | None = None,
    env: Mapping[str, str] | None = None,
    transports: DeviceTransportProviderProtocol | None = None,
    playlist_reader_factory: PlaylistReaderFactory | None = None,
    playlist_publisher_factory: PublisherFactory | None = None,
) -> AsyncIterator[CliRuntime]:
    """Open the runtime; `execute=True` acquires the lock and runs recovery."""
    source_root = Path(__file__).resolve().parents[3]
    path = Path(config_path) if config_path is not None else default_config_path(env, base_dir=source_root)
    store = ConfigStore(path, env=env)
    await store.load()
    runtime_config = store.runtime
    # `infer_base_dir` keeps relative paths independent of an arbitrary CWD.
    base_dir = infer_base_dir(store.path)
    db_options: DatabaseOptions = database_options(runtime_config, base_dir)
    runtime_paths_config = runtime_paths(runtime_config, base_dir)
    catalog_options = catalog_policy(runtime_config)
    playlist_options = playlist_policy(runtime_config)

    def build_reader(entry: DeviceEntry, device: BaseDevice) -> CatalogFileReaderProtocol:
        local_roots = tuple(Path(root.raw) for root in entry.roots if PureWindowsPath(root.raw).drive)
        if local_roots:
            ensure_outside_roots(runtime_paths_config.tmp, local_roots)
        if entry.kind is DeviceKind.WINDOWS:
            from syncope.infra.fs.windows.catalog import WindowsCatalogFileReader

            descriptor = entry.device
            if descriptor is None:
                raise DeviceNotRunnableError(f"device {entry.device_id.value!r} has no usable descriptor")
            return WindowsCatalogFileReader(
                descriptor,
                chunk_bytes=catalog_options.hashing.read_chunk_bytes,
                tag_mode=catalog_options.tag_mode,
            )
        from syncope.infra.adb.catalog import AndroidCatalogFileReader, AndroidSliceCatalogFileReader

        if catalog_options.android.metadata_mode is AndroidMetadataMode.PARTIAL:
            return AndroidSliceCatalogFileReader(
                device,
                max_bytes=catalog_options.android.metadata_max_bytes,
                chunk_bytes=catalog_options.android.metadata_chunk_bytes,
                tag_mode=catalog_options.tag_mode,
            )
        return AndroidCatalogFileReader(
            device,
            tmp_root=runtime_paths_config.tmp,
            max_cache_bytes=catalog_options.hashing.max_cache_bytes,
            chunk_bytes=catalog_options.hashing.read_chunk_bytes,
            tag_mode=catalog_options.tag_mode,
        )

    reader_factory: CatalogReaderFactory = build_reader

    def build_playlist_reader(entry: DeviceEntry, device: BaseDevice) -> PlaylistFileReaderProtocol:
        local_roots = tuple(Path(root.raw) for root in entry.roots if PureWindowsPath(root.raw).drive)
        if local_roots:
            ensure_outside_roots(runtime_paths_config.tmp, local_roots)
        if entry.kind is DeviceKind.WINDOWS:
            from syncope.infra.fs.windows.playlists import WindowsPlaylistFileReader

            descriptor = entry.device
            if descriptor is None:
                raise DeviceNotRunnableError(f"device {entry.device_id.value!r} has no usable descriptor")
            return WindowsPlaylistFileReader(descriptor)
        from syncope.infra.adb.playlists import AndroidPlaylistFileReader

        return AndroidPlaylistFileReader(
            device,
            tmp_root=runtime_paths_config.tmp,
            max_cache_bytes=playlist_options.max_file_bytes,
        )

    selected_playlist_reader_factory: PlaylistReaderFactory = (
        playlist_reader_factory if playlist_reader_factory is not None else build_playlist_reader
    )

    logging_runtime: LoggingRuntime = await start_logging(logging_options(runtime_config, base_dir))
    logger.info("runtime started config=%s", store.path)
    ownership: FileExecutorOwnership | InProcessExecutorOwnership | None = None
    database: Database | None = None
    manager: TaskManager | None = None
    try:
        database = Database(
            db_options.url,
            regex_timeout=db_options.regex_timeout,
            busy_timeout=db_options.busy_timeout,
            echo=db_options.echo,
        )
        await verify_schema(database)
        directory_pairs_config: DirectoryPairsConfig | None = None
        pairs: DirectoryPairs | None = None
        if with_devices:
            files = store.config_files()
            directory_pairs_config = load_directory_pairs(files.directory_pairs, base_dir=base_dir)
            pairs = to_directory_pairs(directory_pairs_config)
            registry: DeviceRegistryProtocol = YamlDeviceRegistry(runtime_config, directory_pairs_config)
            provider = transports if transports is not None else ConfigTransportProvider()
        else:
            registry = _EmptyRegistry()
            provider = transports if transports is not None else _NoTransports()
        uow_factory = cast(TaskUnitOfWorkFactory, database.unit_of_work)
        music_catalog = CatalogService(
            cast(CatalogUnitOfWorkFactory, database.unit_of_work),
            reader_factory,
            catalog_options,
        )
        playlists = PlaylistService(
            cast(PlaylistUnitOfWorkFactory, database.unit_of_work),
            selected_playlist_reader_factory,
            playlist_options,
        )
        matching = MatchingService(database.unit_of_work, to_matching_settings(runtime_config), pairs)
        topology = sync_topology(runtime_config)
        leader = None if topology.value == "bidirectional" else DeviceId(runtime_config.devices.master)
        sync: SyncTaskExecutor | None = None
        if pairs is not None:
            sync = SyncTaskExecutor(
                registry,
                provider,
                pairs,
                uow_factory,
                topology=topology,
                structure_mode=runtime_config.file_structure.mode,
                leader_device_id=leader,
                conflict_policy=runtime_config.devices.conflict_policy,
                audio_extensions=frozenset(extension.value for extension in runtime_config.library.audio_extensions),
                workspace_factory=lambda: CatalogSyncWorkspace(
                    runtime_paths_config.tmp,
                    max_cache_bytes=catalog_options.hashing.max_cache_bytes,
                ),
            )
        playlist_sync: PlaylistSyncService | None = None
        full_sync_planner: FullSyncPlanner | None = None
        full_sync_service: FullSyncTaskService | None = None
        if pairs is not None and (with_playlist_sync or with_full_sync):
            pair_store = PlaylistPairStore(store.config_files().playlist_pairs, base_dir=base_dir)
            playlist_stack = await build_playlist_sync_stack(
                uow_factory=cast(PlaylistSyncUnitOfWorkFactory, database.unit_of_work),
                registry=registry,
                provider=provider,
                playlist_reader_factory=selected_playlist_reader_factory,
                playlist_policy=playlist_options,
                pair_store=pair_store,
                settings=to_playlist_sync_settings(runtime_config),
                matching=matching,
                directory_pairs=pairs,
                playlist_publisher_factory=playlist_publisher_factory,
            )
            playlist_sync = playlist_stack.service
            if with_full_sync and sync is not None:
                full_sync_uow = cast(FullSyncUoWFactoryProtocol, database.unit_of_work)
                full_sync_deletion_planner = FullSyncDeletionPlanner(full_sync_uow)
                full_sync_planner = FullSyncPlanner(
                    sync,
                    playlist_stack.planner,
                    full_sync_deletion_planner,
                    full_sync_uow,
                    to_full_sync_settings(runtime_config),
                    playlist_stack.pairs,
                    provider=provider,
                    reader_factory=selected_playlist_reader_factory,
                    publisher_factory=playlist_stack.publisher_factory,
                )
                full_sync_service = FullSyncTaskService(
                    registry,
                    provider,
                    uow_factory,
                    sync,
                    SyncExecutor(
                        registry,
                        provider,
                        uow_factory,
                        workspace_factory=lambda: CatalogSyncWorkspace(
                            runtime_paths_config.tmp,
                            max_cache_bytes=catalog_options.hashing.max_cache_bytes,
                        ),
                    ),
                    playlist_sync,
                    playlist_stack.reads,
                    selected_playlist_reader_factory,
                    playlist_stack.publisher_factory,
                    playlist_pairs=playlist_stack.pairs,
                    settings=to_full_sync_settings(runtime_config),
                    link_persister=playlist_stack.link_persister,
                    playlist_create_missing=runtime_config.playlists.create_missing,
                    pair_store=playlist_stack.pair_store,
                )
        if with_full_sync and full_sync_service is None:
            raise ConfigValidationError("full sync requires configured directory pairs")
        manager = TaskManager(
            uow_factory,
            registry,
            provider,
            catalog=music_catalog,
            playlists=playlists,
            matching=matching,
            sync=sync,
            playlist_sync=playlist_sync,
            full_sync=full_sync_service,
        )
        deletion_service: DeletionService | None = None
        if with_deletion:
            selected_publisher_factory = (
                playlist_publisher_factory
                if playlist_publisher_factory is not None
                else default_playlist_publisher_factory
            )
            deletion_planner = DeletionPlanner(
                registry,
                provider,
                database.unit_of_work,
                matching,
                to_deletion_planning_settings(runtime_config),
                pairs,
                selected_playlist_reader_factory,
                selected_publisher_factory,
                audio_extensions=frozenset(extension.value for extension in runtime_config.library.audio_extensions),
            )
            deletion_service = DeletionService(
                database.unit_of_work,
                deletion_planner,
                registry,
                provider,
                selected_playlist_reader_factory,
                selected_publisher_factory,
            )
        if execute:
            lock_path = lock_path_for_url(db_options.url)
            if lock_path is None:
                raise ConfigValidationError("scan execution requires an ordinary file-backed SQLite database URL")
            ownership = FileExecutorOwnership(lock_path) if lock_path is not None else InProcessExecutorOwnership()
            try:
                ownership.acquire()
                cleanup_orphan_runs(runtime_paths_config.tmp)
                cleanup_orphan_runs(runtime_paths_config.tmp, prefix=PLAYLIST_RUN_PREFIX)
                await manager.recover()
            except ExecutorBusyError:
                ownership.release()
                raise
            except BaseException:
                ownership.release()
                raise
        device_catalog = DeviceCatalogService(registry, provider, uow_factory)
        yield CliRuntime(
            manager=manager,
            device_catalog=device_catalog,
            music_catalog=music_catalog,
            playlists=playlists,
            matching=matching,
            sync=sync,
            playlist_sync=playlist_sync,
            full_sync_planner=full_sync_planner,
            full_sync=full_sync_service,
            deletion=deletion_service,
            database=database,
            base_dir=base_dir,
            config_path=store.path,
            config=runtime_config,
        )
    finally:
        logger.info("runtime closing")
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(logging_runtime.aclose)
            if database is not None:
                cleanup.push_async_callback(database.close)
            if ownership is not None:
                cleanup.callback(ownership.release)
            if manager is not None:
                cleanup.push_async_callback(manager.shutdown)
