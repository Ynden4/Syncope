"""Builders for kind-specific task contexts from registry entries and sealed plans."""

from __future__ import annotations

from syncope.application.catalog.ports import CatalogExecutorProtocol
from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.tasks import (
    CatalogTaskContext,
    PlaylistSyncTaskContext,
    PlaylistTaskContext,
    SyncTaskContext,
    TaskContext,
)
from syncope.application.playlists.ports import PlaylistExecutorProtocol
from syncope.application.playlists.sync.models import FrozenPlaylistPlan
from syncope.domain.devices.models import DeviceId
from syncope.domain.sync.models import FrozenSyncPlan


def scan_context(entry: DeviceEntry) -> TaskContext:
    """Effective device-scan context; no secrets."""
    return TaskContext(
        device_id=entry.device_id,
        device_name=entry.name,
        device_kind=entry.kind,
        roots=tuple((root.slot, root.raw) for root in entry.roots),
        excluded=tuple((root.slot, root.raw) for root in entry.excluded),
        options=entry.options,
        fingerprint=entry.fingerprint,
    )


def catalog_context(catalog: CatalogExecutorProtocol, entry: DeviceEntry) -> CatalogTaskContext:
    """Catalog policy resolved by the executor for this device."""
    return catalog.context(entry)


def playlist_context(playlists: PlaylistExecutorProtocol, entry: DeviceEntry) -> PlaylistTaskContext:
    """Playlist policy resolved by the executor for this device."""
    return playlists.context(entry)


def sync_apply_context(plan: FrozenSyncPlan) -> SyncTaskContext:
    """Freeze the sealed sync plan used by one apply task."""
    return SyncTaskContext(
        left_device_id=plan.left_device_id,
        right_device_id=plan.right_device_id,
        topology=plan.topology.value,
        structure_mode=plan.structure_mode.value,
        leader_device_id=plan.leader_device_id,
        pair_id=plan.scope.pair_id,
        slot=plan.scope.slot,
        plan_id=plan.plan_id,
        source_fingerprint=plan.left_fingerprint,
        target_fingerprint=plan.right_fingerprint,
        config_fingerprint=plan.config_fingerprint,
        algorithm_version=2,
    )


def playlist_discovery_context(left: DeviceId, right: DeviceId, *, save: bool) -> PlaylistSyncTaskContext:
    """Discovery has no plan id and never writes a sealed plan."""
    return PlaylistSyncTaskContext(
        left_device_id=left,
        right_device_id=right,
        pair_id=None,
        plan_id=None,
        save=save,
    )


def playlist_sync_plan_context(
    left: DeviceId,
    right: DeviceId,
    *,
    pair_id: str | None,
) -> PlaylistSyncTaskContext:
    """Planning freezes the requested pair but has no plan id yet."""
    return PlaylistSyncTaskContext(
        left_device_id=left,
        right_device_id=right,
        pair_id=pair_id,
        plan_id=None,
        save=False,
    )


def playlist_sync_apply_context(plan: FrozenPlaylistPlan) -> PlaylistSyncTaskContext:
    """Apply freezes the sealed playlist plan id and its requested pair."""
    return PlaylistSyncTaskContext(
        left_device_id=plan.left_device_id,
        right_device_id=plan.right_device_id,
        pair_id=plan.requested_pair_id,
        plan_id=plan.plan_id,
        save=False,
    )


__all__ = [
    "catalog_context",
    "playlist_context",
    "playlist_discovery_context",
    "playlist_sync_apply_context",
    "playlist_sync_plan_context",
    "scan_context",
    "sync_apply_context",
]
