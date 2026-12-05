"""Deletion candidate rules and two-stage full-sync composition."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest

from factories.devices import make_android_device, make_root, make_windows_device
from factories.full_sync_plans import make_catalog_plan, make_copy_action, make_full_sync_plan
from factories.paths import make_canonical
from syncope.application.catalog_sync.codec import compute_plan_fingerprint
from syncope.application.catalog_sync.ports import CatalogPlanEvidence
from syncope.application.dto.devices import DeviceEntry, ScanOptions
from syncope.application.dto.sync import SyncPlanOutcome
from syncope.application.dto.tasks import SyncTaskContext
from syncope.application.full_sync.deletion_planner import (
    FullSyncDeletionPlanner,
    SelectedPlaylistPairs,
)
from syncope.application.full_sync.errors import FullSyncPlanningError
from syncope.application.full_sync.models import FullSyncPlan, PreservedReason, WarningSeverity
from syncope.application.full_sync.planner import FullSyncPlanner
from syncope.application.full_sync.ports import CatalogPlanningPort, PlaylistPlanningPort
from syncope.application.playlists.sync.models import FrozenPlaylistPlan
from syncope.application.playlists.sync.planner import PlaylistSyncPreparation
from syncope.config.models import AppConfig, DeletionPlaylistsConfig, ScopePolicy
from syncope.config.pairs import PlaylistPairsConfig
from syncope.domain.devices.models import Device, DeviceId
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.snapshots.models import (
    DeviceSnapshot,
    SnapshotResult,
    TrackSnapshot,
)
from syncope.domain.sync.models import (
    FileEvidence,
    FileStructureMode,
    FrozenSyncPlan,
    ResolvedSyncScope,
    SyncDeletePreview,
    SyncSlotScope,
    SyncTopology,
)
from syncope.domain.tracks.models import Track, TrackDuration, TrackId, TrackTags

NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
PC_ROOT = make_root(r"C:\Music", "music")
PHONE_ROOT = make_root("/storage/emulated/0/Music", "music")
PRIMARY = make_windows_device(roots=(PC_ROOT,), target_root=PC_ROOT)
FOLLOWER = make_android_device(roots=(PHONE_ROOT,), target_root=PHONE_ROOT)
PC_SONG = DeviceLocation(PRIMARY.device_id, r"C:\Music\Artist\song.mp3")
PHONE_SONG = DeviceLocation(FOLLOWER.device_id, "/storage/emulated/0/Music/Artist/song.mp3")
TABLET_SONG = DeviceLocation(DeviceId("tablet"), "/sdcard/Music/Artist/song.mp3")


class FakeCatalog:
    def __init__(self, owners: Mapping[tuple[str, str], Track]) -> None:
        self.owners = owners

    async def lookup_locations(self, keys: Sequence[tuple[DeviceId, str]]):
        requested = {(device.value, key) for device, key in keys}
        return {key: track for key, track in self.owners.items() if key in requested}


class FakePlaylists:
    def __init__(self, outside: Sequence[str] = (), inside: Sequence[str] = ()) -> None:
        self.outside = frozenset(outside)
        self.inside = frozenset(inside)

    async def track_ids_referenced_outside(self, track_ids, *, excluded_locations=()):
        del track_ids, excluded_locations
        return self.outside

    async def track_ids_referenced_in(self, track_ids, *, locations=()):
        del track_ids, locations
        return self.inside


class FakeUoW:
    def __init__(self, catalog: FakeCatalog, playlists: FakePlaylists) -> None:
        self.catalog = catalog
        self.playlists = playlists

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


def _track(track_id: str, *locations: DeviceLocation) -> Track:
    return Track(
        filename="song.mp3",
        duration=TrackDuration(1),
        tags=TrackTags(),
        locations=frozenset(locations),
        track_id=TrackId(track_id),
    )


def _preview(target: DeviceLocation) -> SyncDeletePreview:
    return SyncDeletePreview(
        path=make_canonical("music", "Artist/song.mp3"),
        target=FileEvidence(
            location=target,
            size=10,
            modified_at=NOW,
            sha256="a" * 64,
        ),
        leader_device_id=PRIMARY.device_id,
        proof="exact_locations",
    )


def _snapshot(device: Device, *entries: DeviceLocation) -> SnapshotResult:
    snapshot = DeviceSnapshot(
        device_id=device.device_id,
        taken_at=NOW,
        entries=tuple(TrackSnapshot(location=entry, size=10, modified_at=NOW) for entry in entries),
        kind=device.kind,
        scope=(PC_ROOT.raw if device is PRIMARY else PHONE_ROOT.raw,),
        complete=True,
    )
    return SnapshotResult(snapshot=snapshot)


def _scope() -> ResolvedSyncScope:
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


def _plan(*previews: SyncDeletePreview, topology: SyncTopology = SyncTopology.MASTER_PC) -> FrozenSyncPlan:
    plan = FrozenSyncPlan(
        topology=topology,
        actions=(),
        conflicts=(),
        plan_id="a" * 32,
        created_at=NOW,
        left_device_id=PRIMARY.device_id,
        right_device_id=FOLLOWER.device_id,
        leader_device_id=None if topology is SyncTopology.BIDIRECTIONAL else PRIMARY.device_id,
        structure_mode=FileStructureMode.PRESERVE_TREE,
        scope=_scope(),
        config_fingerprint="b" * 64,
        left_fingerprint="c" * 64,
        right_fingerprint="d" * 64,
        plan_fingerprint="0" * 64,
        observations_complete=True,
        delete_previews=previews,
    )
    return replace(plan, plan_fingerprint=compute_plan_fingerprint(plan))


def _owner_key(location: DeviceLocation) -> tuple[str, str]:
    return location.device_id.value, location_keys(location).path_key


async def _candidates(
    plan: FrozenSyncPlan,
    owners: Mapping[tuple[str, str], Track],
    *,
    playlists: FakePlaylists | None = None,
    phone_entries: tuple[DeviceLocation, ...] = (PHONE_SONG,),
    scope_policy: ScopePolicy = ScopePolicy.DEVICE,
):
    uow = FakeUoW(FakeCatalog(owners), playlists or FakePlaylists())
    planner = FullSyncDeletionPlanner(lambda: uow)
    return await planner.candidates(
        plan=plan,
        devices={PRIMARY.device_id: PRIMARY, FOLLOWER.device_id: FOLLOWER},
        snapshots={
            PRIMARY.device_id: _snapshot(PRIMARY),
            FOLLOWER.device_id: _snapshot(FOLLOWER, *phone_entries),
        },
        selected=SelectedPlaylistPairs(pairs=(), locations=(), pair_keys=frozenset(), requested_pair_id=None),
        scope_policy=scope_policy,
    )


async def test_master_last_copy_is_unlinked_and_deleted() -> None:
    plan = _plan(_preview(PHONE_SONG))
    owner = _track("track-1", PHONE_SONG)
    candidates = await _candidates(plan, {_owner_key(PHONE_SONG): owner})
    assert len(candidates.unlinks) == 1
    assert candidates.unlinks[0].track_id == owner.track_id
    assert candidates.catalog_delete_track_ids == (owner.track_id,)
    assert candidates.preserved_tracks == ()
    assert (PHONE_SONG.device_id.value, location_keys(PHONE_SONG).path_key) in candidates.suppressed_path_keys


async def test_remaining_copy_unlinks_but_preserves_row() -> None:
    plan = _plan(_preview(PHONE_SONG))
    owner = _track("track-1", PHONE_SONG, PC_SONG)
    candidates = await _candidates(plan, {_owner_key(PHONE_SONG): owner})
    assert len(candidates.unlinks) == 1
    assert candidates.catalog_delete_track_ids == ()
    assert candidates.preserved_tracks[0].reason is PreservedReason.REMAINING_COPY


async def test_outside_pair_copy_preserves_row_with_warning() -> None:
    plan = _plan(_preview(PHONE_SONG))
    owner = _track("track-1", PHONE_SONG, TABLET_SONG)
    candidates = await _candidates(plan, {_owner_key(PHONE_SONG): owner})
    assert candidates.catalog_delete_track_ids == ()
    assert candidates.preserved_tracks[0].reason is PreservedReason.OUTSIDE_PAIR
    assert {warning.code for warning in candidates.warnings} >= {"outside_pair_copy_preserved"}
    assert all(warning.severity is WarningSeverity.PARTIAL for warning in candidates.warnings)


async def test_playlist_reference_outside_pair_preserves_row() -> None:
    plan = _plan(_preview(PHONE_SONG))
    owner = _track("track-1", PHONE_SONG)
    candidates = await _candidates(
        plan,
        {_owner_key(PHONE_SONG): owner},
        playlists=FakePlaylists(outside=("track-1",)),
    )
    assert candidates.catalog_delete_track_ids == ()
    assert candidates.preserved_tracks[0].reason is PreservedReason.OUTSIDE_PLAYLIST_DB_REFS
    assert {warning.code for warning in candidates.warnings} >= {"outside_playlist_refs_preserved"}


async def test_unmanaged_orphan_is_preserved_with_partial_warning() -> None:
    plan = _plan(_preview(PHONE_SONG))
    candidates = await _candidates(plan, {})
    assert candidates.unlinks == ()
    assert candidates.catalog_delete_track_ids == ()
    assert candidates.warnings[0].code == "unmanaged_orphan"
    assert candidates.warnings[0].severity is WarningSeverity.PARTIAL


async def test_catalog_scope_with_out_of_scope_copy_skips_candidate_entirely() -> None:
    plan = _plan(_preview(PHONE_SONG))
    owner = _track("track-1", PHONE_SONG, TABLET_SONG)
    candidates = await _candidates(
        plan,
        {_owner_key(PHONE_SONG): owner},
        scope_policy=ScopePolicy.CATALOG_SCOPE,
    )
    assert candidates.unlinks == ()
    assert candidates.catalog_delete_track_ids == ()
    assert candidates.preserved_tracks == ()
    assert candidates.warnings == ()


async def test_bidirectional_preview_never_unlinks_or_deletes() -> None:
    plan = _plan(_preview(PHONE_SONG), topology=SyncTopology.BIDIRECTIONAL)
    owner = _track("track-1", PHONE_SONG)
    candidates = await _candidates(plan, {_owner_key(PHONE_SONG): owner})
    assert candidates.unlinks == ()
    assert candidates.catalog_delete_track_ids == ()
    assert candidates.preserved_tracks[0].reason is PreservedReason.BIDIRECTIONAL_PREVIEW
    assert candidates.warnings[0].code == "bidirectional_preview_preserved"
    assert candidates.warnings[0].severity is WarningSeverity.INFO


class _FakeCatalogPlanner:
    def __init__(self, plan: FrozenSyncPlan, left: SnapshotResult, right: SnapshotResult) -> None:
        self.plan = plan
        self.left = left
        self.right = right
        self.plan_calls = 0

    async def prepare(self, left, right, *, slot, pair_id, plan_id):
        del left, right, slot, pair_id, plan_id
        return cast(SyncTaskContext, object())

    async def plan_with_evidence(self, context, left, right, *, on_progress, is_stopping):
        del context, left, right, on_progress, is_stopping
        self.plan_calls += 1
        return CatalogPlanEvidence(
            outcome=SyncPlanOutcome(self.plan),
            left_snapshot=self.left,
            right_snapshot=self.right,
        )


class _FakePlaylistPlanner:
    def __init__(self) -> None:
        self.schema_versions: list[int] = []
        self.projections: list[object] = []

    async def prepare(self, left_device_id, right_device_id, pair_id, *, pair_ids=None):
        del pair_id
        return PlaylistSyncPreparation(
            left_entry=_entry(PRIMARY),
            right_entry=_entry(FOLLOWER),
            pairs=(),
            requested_pair_id=None,
            config_fingerprint="e" * 64,
        )

    async def plan(self, preparation, *, projection=None, suppressed_path_keys=frozenset(), schema_version=2):
        del preparation, suppressed_path_keys
        self.schema_versions.append(schema_version)
        self.projections.append(projection)
        return FrozenPlaylistPlan(
            plan_id=uuid4().hex,
            created_at=NOW,
            left_device_id=PRIMARY.device_id,
            right_device_id=FOLLOWER.device_id,
            requested_pair_id=None,
            config_fingerprint="e" * 64,
            schema_version=3,
            algorithm_version=3,
        )


def _entry(device: Device) -> DeviceEntry:
    return DeviceEntry(
        device_id=device.device_id,
        name=device.name or device.device_id.value,
        kind=device.kind,
        enabled=True,
        roots=device.roots,
        target_root=device.target_root,
        excluded=device.excluded,
        options=ScanOptions(workers=1, progress_interval=1.0),
        fingerprint="f" * 64,
        device=device,
    )


async def test_full_sync_planner_scans_once_and_seals_schema3_playlists() -> None:
    catalog_plan = _plan()
    catalog = _FakeCatalogPlanner(
        catalog_plan,
        _snapshot(PRIMARY),
        _snapshot(FOLLOWER),
    )
    playlist = _FakePlaylistPlanner()
    uow = FakeUoW(FakeCatalog({}), FakePlaylists())
    deletion = FullSyncDeletionPlanner(lambda: uow)
    config = cast(
        AppConfig,
        SimpleNamespace(deletion=SimpleNamespace(playlists=DeletionPlaylistsConfig())),
    )
    planner = FullSyncPlanner(
        cast(CatalogPlanningPort, catalog),
        cast(PlaylistPlanningPort, playlist),
        deletion,
        lambda: uow,
        config,
        PlaylistPairsConfig(schema_version=1),
    )
    plan = await planner.plan(
        plan_id=catalog_plan.plan_id,
        left=_entry(PRIMARY),
        right=_entry(FOLLOWER),
        slot=None,
        pair_id=None,
        playlist_pair_id=None,
        scope_policy=ScopePolicy.DEVICE,
        on_progress=lambda progress: None,
        is_stopping=lambda: False,
    )
    assert isinstance(plan, FullSyncPlan)
    assert catalog.plan_calls == 1
    assert playlist.schema_versions == [3]
    assert plan.playlist_plan.schema_version == 3


async def test_copy_target_owned_by_another_track_blocks_before_any_task() -> None:
    catalog_plan = make_catalog_plan(make_copy_action(), plan_id="a" * 32)
    source = DeviceLocation(PRIMARY.device_id, r"C:\Music\A.flac")
    target = DeviceLocation(FOLLOWER.device_id, "/storage/emulated/0/Music/A.flac")
    owners = {
        (PRIMARY.device_id.value, location_keys(source).path_key): _track("source", source),
        (FOLLOWER.device_id.value, location_keys(target).path_key): _track(
            "other",
            target,
            DeviceLocation(DeviceId("tablet"), "/sdcard/Music/other.mp3"),
        ),
    }
    catalog = _FakeCatalogPlanner(
        catalog_plan,
        _snapshot(PRIMARY),
        _snapshot(FOLLOWER),
    )
    playlist = _FakePlaylistPlanner()
    uow = FakeUoW(FakeCatalog(owners), FakePlaylists())
    config = cast(
        AppConfig,
        SimpleNamespace(deletion=SimpleNamespace(playlists=DeletionPlaylistsConfig())),
    )
    planner = FullSyncPlanner(
        cast(CatalogPlanningPort, catalog),
        cast(PlaylistPlanningPort, playlist),
        FullSyncDeletionPlanner(lambda: uow),
        lambda: uow,
        config,
        PlaylistPairsConfig(schema_version=1),
    )
    with pytest.raises(FullSyncPlanningError) as error:
        await planner.plan(
            plan_id=catalog_plan.plan_id,
            left=_entry(PRIMARY),
            right=_entry(FOLLOWER),
            slot=None,
            pair_id=None,
            playlist_pair_id=None,
            scope_policy=ScopePolicy.DEVICE,
            on_progress=lambda progress: None,
            is_stopping=lambda: False,
        )
    assert error.value.code == "target_catalog_owner_conflict"
    assert playlist.schema_versions == []


__all__ = ["FullSyncPlan", "location_keys"]


def test_full_sync_accepts_partial_android_catalog_observations() -> None:
    catalog = replace(_plan(), observations_complete=False)
    plan = make_full_sync_plan(catalog_plan=catalog, plan_id=catalog.plan_id)
    assert plan.catalog_plan.observations_complete is False


async def test_single_location_stale_target_owner_is_reconciled() -> None:
    catalog_plan = make_catalog_plan(make_copy_action(), plan_id="c" * 32)
    source = DeviceLocation(PRIMARY.device_id, r"C:\Music\A.flac")
    target = DeviceLocation(FOLLOWER.device_id, "/storage/emulated/0/Music/A.flac")
    owners = {
        (PRIMARY.device_id.value, location_keys(source).path_key): _track("source", source),
        (FOLLOWER.device_id.value, location_keys(target).path_key): _track("stale", target),
    }
    catalog = _FakeCatalogPlanner(catalog_plan, _snapshot(PRIMARY), _snapshot(FOLLOWER))
    playlist = _FakePlaylistPlanner()
    uow = FakeUoW(FakeCatalog(owners), FakePlaylists())
    config = cast(
        AppConfig,
        SimpleNamespace(deletion=SimpleNamespace(playlists=DeletionPlaylistsConfig())),
    )
    planner = FullSyncPlanner(
        cast(CatalogPlanningPort, catalog),
        cast(PlaylistPlanningPort, playlist),
        FullSyncDeletionPlanner(lambda: uow),
        lambda: uow,
        config,
        PlaylistPairsConfig(schema_version=1),
    )
    plan = await planner.plan(
        plan_id=catalog_plan.plan_id,
        left=_entry(PRIMARY),
        right=_entry(FOLLOWER),
        slot=None,
        pair_id=None,
        playlist_pair_id=None,
        scope_policy=ScopePolicy.DEVICE,
        on_progress=lambda progress: None,
        is_stopping=lambda: False,
    )
    assert [track.value for track in plan.deletion_plan.merged_track_ids] == ["stale"]
    assert plan.deletion_plan.catalog_delete_track_ids == ()


def test_auto_playlist_pair_outside_managed_roots_is_skipped() -> None:
    from syncope.application.full_sync.deletion_planner import select_playlist_pairs

    pairs = PlaylistPairsConfig.model_validate(
        {
            "schema_version": 1,
            "pairs": [
                {
                    "id": "outside",
                    "name": "Outside",
                    "source": "manual",
                    "matched_by": "manual",
                    "refs": {
                        "pc": {"path": r"C:\Other\Mix.m3u8", "name": "Mix"},
                        "phone": {"path": "/storage/emulated/0/Music/Playlists/Mix.m3u8", "name": "Mix"},
                    },
                }
            ],
        }
    )
    selected = select_playlist_pairs(
        pairs,
        {PRIMARY.device_id: PRIMARY, FOLLOWER.device_id: FOLLOWER},
        PRIMARY.device_id,
        FOLLOWER.device_id,
        None,
    )
    assert selected.pairs == ()
    assert selected.locations == ()
    assert len(selected.skipped) == 1
    assert selected.skipped[0][0] == "outside"
