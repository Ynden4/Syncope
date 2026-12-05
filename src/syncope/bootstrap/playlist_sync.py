"""Composition of the playlist discovery and synchronization slice."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

from syncope.application.devices.ports import (
    DeviceRegistryProtocol,
    DeviceTransportProviderProtocol,
)
from syncope.application.dto.playlists import PlaylistScanPolicy
from syncope.application.errors import DeviceNotRunnableError
from syncope.application.matching.service import MatchingService
from syncope.application.playlists.ports import PlaylistReaderFactory
from syncope.application.playlists.sync.executor import PlaylistSyncExecutor
from syncope.application.playlists.sync.models import CreatedPairLink
from syncope.application.playlists.sync.pairing import PlaylistPairDiscovery
from syncope.application.playlists.sync.planner import PlaylistSyncPlanner
from syncope.application.playlists.sync.reads import PlaylistSyncReads, PlaylistSyncUnitOfWorkFactory
from syncope.application.playlists.sync.service import PlaylistSyncService
from syncope.application.playlists.sync.writer import (
    PlaylistReplacePublisherProtocol,
    PlaylistSyncWriter,
    PublisherFactory,
)
from syncope.config.models import AppConfig
from syncope.config.pairs import DirectoryPairsConfig, PlaylistPairsConfig
from syncope.config.pairs_store import PlaylistPairStore
from syncope.domain.devices.models import Device, DeviceKind
from syncope.domain.devices.ports import BaseDevice


def publisher_factory(device: Device, transport: BaseDevice) -> PlaylistReplacePublisherProtocol:
    """Build the narrow publisher for one configured device and its live transport."""
    if device.kind is DeviceKind.WINDOWS:
        from syncope.infra.fs.windows.playlist_publish import WindowsPlaylistPublisher

        return WindowsPlaylistPublisher(device)
    from syncope.infra.adb.android_device import AndroidDevice

    if not isinstance(transport, AndroidDevice):
        raise DeviceNotRunnableError(f"device {device.device_id.value!r} has no Android playlist transport")
    return transport.playlist_publisher()


@dataclass(frozen=True, slots=True)
class PlaylistSyncStack:
    """Reads, planner, facade and pair config shared with full sync."""

    service: PlaylistSyncService
    planner: PlaylistSyncPlanner
    reads: PlaylistSyncReads
    pairs: PlaylistPairsConfig
    publisher_factory: PublisherFactory


async def build_playlist_sync_stack(
    *,
    uow_factory: PlaylistSyncUnitOfWorkFactory,
    registry: DeviceRegistryProtocol,
    provider: DeviceTransportProviderProtocol,
    playlist_reader_factory: PlaylistReaderFactory,
    playlist_policy: PlaylistScanPolicy,
    pair_store: PlaylistPairStore,
    config: AppConfig,
    matching: MatchingService,
    directory_pairs: DirectoryPairsConfig,
    playlist_publisher_factory: PublisherFactory | None = None,
) -> PlaylistSyncStack:
    """Assemble reads, discovery, planning, execution and the application facade."""
    pair_config = await pair_store.load_or_empty()
    sync_reads = PlaylistSyncReads(
        uow_factory,
        playlist_reader_factory,
        max_file_bytes=playlist_policy.max_file_bytes,
        max_entries=playlist_policy.max_entries,
    )
    discovery = PlaylistPairDiscovery(sync_reads, registry, provider, pair_store)
    planner = PlaylistSyncPlanner(
        sync_reads,
        registry,
        provider,
        config,
        pair_config,
        directory_pairs=directory_pairs,
        pairs_store=pair_store,
        matching=matching,
    )

    async def persist_link(link: CreatedPairLink) -> None:
        await pair_store.persist_created_ref(link.expected, link.desired)

    selected_publisher_factory = (
        playlist_publisher_factory if playlist_publisher_factory is not None else publisher_factory
    )
    writer = PlaylistSyncWriter(
        sync_reads,
        selected_publisher_factory,
        link_persister=persist_link,
    )
    executor = PlaylistSyncExecutor(
        cast(Any, uow_factory),
        sync_reads,
        writer,
        pairs_store=pair_store,
    )
    return PlaylistSyncStack(
        service=PlaylistSyncService(discovery, planner, executor, provider),
        planner=planner,
        reads=sync_reads,
        pairs=pair_config,
        publisher_factory=selected_publisher_factory,
    )


async def build_playlist_sync_service(
    *,
    uow_factory: PlaylistSyncUnitOfWorkFactory,
    registry: DeviceRegistryProtocol,
    provider: DeviceTransportProviderProtocol,
    playlist_reader_factory: PlaylistReaderFactory,
    playlist_policy: PlaylistScanPolicy,
    pair_store: PlaylistPairStore,
    config: AppConfig,
    matching: MatchingService,
    directory_pairs: DirectoryPairsConfig,
    playlist_publisher_factory: PublisherFactory | None = None,
) -> PlaylistSyncService:
    stack = await build_playlist_sync_stack(
        uow_factory=uow_factory,
        registry=registry,
        provider=provider,
        playlist_reader_factory=playlist_reader_factory,
        playlist_policy=playlist_policy,
        pair_store=pair_store,
        config=config,
        matching=matching,
        directory_pairs=directory_pairs,
        playlist_publisher_factory=playlist_publisher_factory,
    )
    return stack.service


__all__ = [
    "PlaylistSyncStack",
    "build_playlist_sync_service",
    "build_playlist_sync_stack",
    "publisher_factory",
]
