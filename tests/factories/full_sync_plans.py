"""Builders for sealed full-sync plans used by unit, integration and e2e tests."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

from factories.devices import make_android_device, make_root, make_windows_device
from factories.paths import make_canonical, make_location
from syncope.application.catalog_sync.codec import compute_plan_fingerprint
from syncope.application.deletion.models import DeletionTarget, PlaylistGuard
from syncope.application.full_sync.models import (
    FullSyncDeletionPlan,
    FullSyncPlan,
    FullSyncUnlink,
    full_sync_config_fingerprint,
)
from syncope.application.playlists.sync.models import FrozenPlaylistPlan
from syncope.config.models import ScopePolicy
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.sync.models import (
    FileStructureMode,
    FrozenSyncPlan,
    ResolvedSyncScope,
    SyncAction,
    SyncActionKind,
    SyncSlotScope,
    SyncTopology,
)
from syncope.domain.tracks.models import TrackId

NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
DIGEST = "a" * 64
PC_ROOT = make_root(r"C:\Music", "music")
PHONE_ROOT = make_root("/storage/emulated/0/Music", "music")
PC = make_windows_device(roots=(PC_ROOT,), target_root=PC_ROOT)
PHONE = make_android_device(roots=(PHONE_ROOT,), target_root=PHONE_ROOT)
PC_PLAYLIST = r"C:\Music\Playlists\Mix.m3u8"
PHONE_PLAYLIST = "/storage/emulated/0/Music/Playlists/Mix.m3u8"


def make_scope() -> ResolvedSyncScope:
    return ResolvedSyncScope(
        mode="all",
        slots=(
            SyncSlotScope(
                slot="music",
                left_roots=(PC_ROOT,),
                right_roots=(PHONE_ROOT,),
                left_target=PC_ROOT,
                right_target=PHONE_ROOT,
            ),
        ),
    )


def make_catalog_plan(
    *actions: SyncAction,
    topology: SyncTopology = SyncTopology.MASTER_PC,
    plan_id: str | None = None,
) -> FrozenSyncPlan:
    plan = FrozenSyncPlan(
        topology=topology,
        actions=actions,
        conflicts=(),
        plan_id=plan_id or uuid4().hex,
        created_at=NOW,
        left_device_id=PC.device_id,
        right_device_id=PHONE.device_id,
        leader_device_id=None if topology is SyncTopology.BIDIRECTIONAL else PC.device_id,
        structure_mode=FileStructureMode.PRESERVE_TREE,
        scope=make_scope(),
        config_fingerprint="b" * 64,
        left_fingerprint="c" * 64,
        right_fingerprint="d" * 64,
        plan_fingerprint="0" * 64,
        observations_complete=True,
    )
    return replace(plan, plan_fingerprint=compute_plan_fingerprint(plan))


def make_copy_action(
    source: str = r"C:\Music\A.flac",
    target: str = "/storage/emulated/0/Music/A.flac",
) -> SyncAction:
    return SyncAction(
        kind=SyncActionKind.COPY,
        path=make_canonical("music", "A.flac"),
        source=make_location("pc", source),
        target=make_location("phone", target),
        expected_size=4,
        expected_modified_at=NOW,
    )


def make_playlist_plan(*, schema_version: int = 3) -> FrozenPlaylistPlan:
    return FrozenPlaylistPlan(
        plan_id=uuid4().hex,
        created_at=NOW,
        left_device_id=PC.device_id,
        right_device_id=PHONE.device_id,
        requested_pair_id=None,
        config_fingerprint="e" * 64,
        schema_version=schema_version,  # type: ignore[arg-type]
        algorithm_version=schema_version,  # type: ignore[arg-type]
    )


def make_target(device_id: str, raw_path: str) -> DeletionTarget:
    return DeletionTarget(
        location=make_location(device_id, raw_path),
        expected=FilePrecondition(size=4, modified_at=NOW),
        sha256=DIGEST,
    )


def make_deletion_plan(
    *,
    unlinks: tuple[FullSyncUnlink, ...] = (),
    purges: tuple[PlaylistGuard, ...] = (),
    delete_track_ids: tuple[TrackId, ...] = (),
    merged_track_ids: tuple[TrackId, ...] = (),
    topology: SyncTopology = SyncTopology.MASTER_PC,
) -> FullSyncDeletionPlan:
    return FullSyncDeletionPlan(
        topology=topology,
        scope_policy=ScopePolicy.DEVICE,
        unlinks=unlinks,
        playlist_purges=purges,
        catalog_delete_track_ids=delete_track_ids,
        merged_track_ids=merged_track_ids,
        preserved_tracks=(),
        warnings=(),
        config_fingerprint="9" * 64,
    )


def make_full_sync_plan(
    *,
    catalog_plan: FrozenSyncPlan | None = None,
    playlist_plan: FrozenPlaylistPlan | None = None,
    deletion_plan: FullSyncDeletionPlan | None = None,
    plan_id: str | None = None,
    scope_policy: ScopePolicy = ScopePolicy.DEVICE,
) -> FullSyncPlan:
    catalog = catalog_plan if catalog_plan is not None else make_catalog_plan(plan_id=plan_id)
    playlist = playlist_plan if playlist_plan is not None else make_playlist_plan()
    deletion = deletion_plan if deletion_plan is not None else make_deletion_plan()
    identifier = catalog.plan_id
    return FullSyncPlan(
        plan_id=identifier,
        created_at=NOW,
        left_device_id=PC.device_id,
        right_device_id=PHONE.device_id,
        topology=catalog.topology,
        scope_policy=scope_policy,
        catalog_plan=catalog,
        playlist_plan=playlist,
        deletion_plan=deletion,
        config_fingerprint=full_sync_config_fingerprint(
            catalog.config_fingerprint,
            playlist.config_fingerprint,
            deletion.config_fingerprint,
            scope_policy,
        ),
    )


__all__ = [
    "DIGEST",
    "NOW",
    "PC",
    "PC_PLAYLIST",
    "PHONE",
    "PHONE_PLAYLIST",
    "make_catalog_plan",
    "make_copy_action",
    "make_deletion_plan",
    "make_full_sync_plan",
    "make_playlist_plan",
    "make_scope",
    "make_target",
]
