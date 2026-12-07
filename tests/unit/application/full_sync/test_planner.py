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
from factories.full_sync_plans import (
    DIGEST,
    PHONE_PLAYLIST,
    make_catalog_plan,
    make_copy_action,
    make_full_sync_plan,
)
from factories.paths import make_canonical
from syncope.application.catalog_sync.codec import compute_plan_fingerprint
from syncope.application.catalog_sync.ports import CatalogPlanEvidence
from syncope.application.dto.devices import DeviceEntry, ScanOptions
from syncope.application.dto.sync import SyncPlanOutcome
from syncope.application.dto.tasks import SyncTaskContext
from syncope.application.evidence import HashingBudget
from syncope.application.full_sync.deletion_planner import (
    FullSyncDeletionPlanner,
    SelectedPlaylistPairs,
)
from syncope.application.full_sync.errors import FullSyncPlanningError
from syncope.application.full_sync.models import FullSyncPlan, PreservedReason, WarningSeverity
from syncope.application.full_sync.planner import FullSyncPlanner
from syncope.application.full_sync.ports import CatalogPlanningPort, PlaylistPlanningPort
from syncope.application.playlists.sync.models import (
    CopyProjection,
    FrozenPairPlan,
    FrozenPlaylistPlan,
    Issue,
    ProjectedCopy,
    TrackOccurrence,
)
from syncope.application.playlists.sync.planner import (
    FrozenPlaylistPair,
    PlaylistSyncPlanner,
    PlaylistSyncPreparation,
)
from syncope.application.settings.pairs import PlaylistPair, PlaylistPairs
from syncope.application.settings.policies import (
    DeletionPlaylistsPolicy,
    FullSyncSettings,
    PlaylistSyncSettings,
)
from syncope.config.converters import to_playlist_pairs
from syncope.config.models import MissingEntriesMode, MissingPlaylistsMode, ScopePolicy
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
    def __init__(self, *, missing_issue: bool = False, master_case: str | None = None) -> None:
        self.schema_versions: list[int] = []
        self.projections: list[object] = []
        self.missing_modes: list[object] = []
        self.missing_scopes: list[object] = []
        self.allow_missing_playlists: list[bool] = []
        self.missing_issue = missing_issue
        self.master_case = master_case

    @staticmethod
    def _source_pair() -> PlaylistPair:
        return to_playlist_pairs(
            PlaylistPairsConfig.model_validate(
                {
                    "schema_version": 1,
                    "pairs": [
                        {
                            "id": "pair-1",
                            "name": "Mix",
                            "source": "manual",
                            "matched_by": "manual",
                            "refs": {
                                "pc": {"path": r"C:\Music\Playlists\Mix.m3u8", "name": "Mix"},
                                "phone": {"path": PHONE_PLAYLIST, "name": "Mix"},
                            },
                        }
                    ],
                }
            )
        ).pairs[0]

    async def prepare(
        self,
        left_device_id,
        right_device_id,
        pair_id,
        *,
        pair_ids=None,
        missing_entries_mode=None,
    ):
        del pair_id
        self.missing_modes.append(missing_entries_mode)
        pairs = ()
        if self.master_case is not None:
            source = self._source_pair()
            pairs = (
                FrozenPlaylistPair(
                    pair_id="pair-1",
                    mode="master",
                    leader_device_id=PRIMARY.device_id,
                    left_ref=source.refs["pc"],
                    right_ref=source.refs["phone"],
                    left_duplicates="off",
                    right_duplicates="off",
                    source_config=source,
                ),
            )
        return PlaylistSyncPreparation(
            left_entry=_entry(PRIMARY),
            right_entry=_entry(FOLLOWER),
            pairs=pairs,
            requested_pair_id=None,
            config_fingerprint="e" * 64,
        )

    async def plan(
        self,
        preparation,
        *,
        projection=None,
        suppressed_path_keys=frozenset(),
        schema_version=2,
        missing_scope=None,
        allow_missing_playlists=False,
    ):
        del preparation, suppressed_path_keys
        self.schema_versions.append(schema_version)
        self.projections.append(projection)
        self.missing_scopes.append(missing_scope)
        self.allow_missing_playlists.append(allow_missing_playlists)
        pairs = ()
        if self.missing_issue:
            pairs = (
                FrozenPairPlan(
                    pair_id="pair-1",
                    mode="bidirectional",
                    leader_device_id=None,
                    left=None,
                    right=None,
                    left_duplicates="off",
                    right_duplicates="off",
                    issues=(Issue(code="missing_entry", device_id=None, line=4, blocking=False),),
                ),
            )
        if self.master_case is not None:
            issues = []
            right = None
            if self.master_case == "follower_present":
                issues.append(
                    Issue(
                        code="playlist_create_wrong_direction",
                        device_id=PRIMARY.device_id,
                        line=None,
                        blocking=True,
                    )
                )
                right = FileEvidence(
                    location=DeviceLocation(FOLLOWER.device_id, PHONE_PLAYLIST),
                    size=10,
                    modified_at=NOW,
                    sha256=DIGEST,
                )
            else:
                issues.append(Issue(code="playlist_missing", device_id=PRIMARY.device_id, line=None, blocking=True))
                issues.append(Issue(code="playlist_missing", device_id=FOLLOWER.device_id, line=None, blocking=False))
            pairs = (
                FrozenPairPlan(
                    pair_id="pair-1",
                    mode="master",
                    leader_device_id=PRIMARY.device_id,
                    left=None,
                    right=right,
                    left_duplicates="off",
                    right_duplicates="off",
                    issues=tuple(issues),
                ),
            )
        return FrozenPlaylistPlan(
            plan_id=uuid4().hex,
            created_at=NOW,
            left_device_id=PRIMARY.device_id,
            right_device_id=FOLLOWER.device_id,
            requested_pair_id=None,
            config_fingerprint="e" * 64,
            pairs=pairs,
            schema_version=3,
            algorithm_version=3,
        )


def _full_sync_config(
    *,
    missing_entries: MissingEntriesMode = MissingEntriesMode.OFF,
    missing_playlists: MissingPlaylistsMode = MissingPlaylistsMode.KEEP,
) -> FullSyncSettings:
    return FullSyncSettings(
        scope_policy=ScopePolicy.DEVICE,
        missing_entries=missing_entries,
        missing_playlists=missing_playlists,
        playlists_create_missing=False,
        deletion_playlists=DeletionPlaylistsPolicy(purge=False, unsupported="block"),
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
    config = _full_sync_config()
    planner = FullSyncPlanner(
        cast(CatalogPlanningPort, catalog),
        cast(PlaylistPlanningPort, playlist),
        deletion,
        lambda: uow,
        config,
        PlaylistPairs(schema_version=1, pairs=()),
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
    assert playlist.missing_modes == [MissingEntriesMode.OFF]
    assert playlist.missing_scopes[0][0].slot == "music"
    assert playlist.allow_missing_playlists == [True]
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
    config = _full_sync_config()
    planner = FullSyncPlanner(
        cast(CatalogPlanningPort, catalog),
        cast(PlaylistPlanningPort, playlist),
        FullSyncDeletionPlanner(lambda: uow),
        lambda: uow,
        config,
        PlaylistPairs(schema_version=1, pairs=()),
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
    config = _full_sync_config()
    planner = FullSyncPlanner(
        cast(CatalogPlanningPort, catalog),
        cast(PlaylistPlanningPort, playlist),
        FullSyncDeletionPlanner(lambda: uow),
        lambda: uow,
        config,
        PlaylistPairs(schema_version=1, pairs=()),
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


async def _run_with_master(
    case: str,
    *,
    missing_playlists: MissingPlaylistsMode,
) -> FullSyncPlan:
    catalog_plan = _plan()
    catalog = _FakeCatalogPlanner(catalog_plan, _snapshot(PRIMARY), _snapshot(FOLLOWER))
    playlist = _FakePlaylistPlanner(master_case=case)
    uow = FakeUoW(FakeCatalog({}), FakePlaylists())
    config = _full_sync_config(missing_playlists=missing_playlists)
    planner = FullSyncPlanner(
        cast(CatalogPlanningPort, catalog),
        cast(PlaylistPlanningPort, playlist),
        FullSyncDeletionPlanner(lambda: uow),
        lambda: uow,
        config,
        PlaylistPairs(schema_version=1, pairs=()),
    )
    return await planner.plan(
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


async def test_master_missing_playlist_is_deleted_with_the_follower_copy() -> None:
    plan = await _run_with_master("follower_present", missing_playlists=MissingPlaylistsMode.DELETE)
    deletions = plan.deletion_plan.playlist_deletes
    assert len(deletions) == 1
    deletion = deletions[0]
    assert deletion.pair_id == "pair-1"
    assert deletion.manual is True
    assert deletion.cleanup_only is False
    assert deletion.target.location.raw_path == PHONE_PLAYLIST
    assert deletion.target.expected is not None
    assert deletion.target.sha256 == DIGEST
    assert plan.playlist_plan.pairs[0].blocking is False


async def test_master_missing_playlist_report_keeps_files_and_configuration() -> None:
    plan = await _run_with_master("follower_present", missing_playlists=MissingPlaylistsMode.REPORT)
    assert plan.deletion_plan.playlist_deletes == ()
    assert plan.playlist_plan.pairs[0].blocking is False
    assert plan.playlist_plan.writes == ()


async def test_both_absent_master_playlist_plans_cleanup_only() -> None:
    plan = await _run_with_master("both_absent", missing_playlists=MissingPlaylistsMode.DELETE)
    deletions = plan.deletion_plan.playlist_deletes
    assert len(deletions) == 1
    assert deletions[0].cleanup_only is True
    assert deletions[0].target.expected is None
    assert deletions[0].target.sha256 is None
    assert deletions[0].target.location.raw_path == PHONE_PLAYLIST


async def test_master_missing_playlist_keeps_the_current_blocking_behavior() -> None:
    with pytest.raises(FullSyncPlanningError) as error:
        await _run_with_master("follower_present", missing_playlists=MissingPlaylistsMode.KEEP)
    assert error.value.code == "playlist_plan_blocked"


async def test_missing_entry_issues_become_info_warnings() -> None:
    catalog_plan = _plan()
    catalog = _FakeCatalogPlanner(catalog_plan, _snapshot(PRIMARY), _snapshot(FOLLOWER))
    playlist = _FakePlaylistPlanner(missing_issue=True)
    uow = FakeUoW(FakeCatalog({}), FakePlaylists())
    config = _full_sync_config(missing_entries=MissingEntriesMode.REPORT)
    planner = FullSyncPlanner(
        cast(CatalogPlanningPort, catalog),
        cast(PlaylistPlanningPort, playlist),
        FullSyncDeletionPlanner(lambda: uow),
        lambda: uow,
        config,
        PlaylistPairs(schema_version=1, pairs=()),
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
    assert playlist.missing_modes == [MissingEntriesMode.REPORT]
    warnings = [warning for warning in plan.deletion_plan.warnings if warning.code == "missing_entry"]
    assert len(warnings) == 1
    assert warnings[0].severity is WarningSeverity.INFO
    assert plan.deletion_plan.partial is False


def _projected(track_id: str, path: str, *, size: int = 10, sha256: str | None = None) -> ProjectedCopy:
    return ProjectedCopy(
        track_id=TrackId(track_id),
        target=DeviceLocation(FOLLOWER.device_id, path),
        expected_size=size,
        expected_modified_at=NOW,
        expected_sha256=sha256,
    )


def _occurrence(track_id: str, path: str, line: int) -> TrackOccurrence:
    return TrackOccurrence(
        location=DeviceLocation(FOLLOWER.device_id, path),
        track_id=TrackId(track_id),
        line=line,
    )


async def _dedupe(mode: str, projection: CopyProjection, occurrences: tuple[TrackOccurrence, ...]):
    planner = PlaylistSyncPlanner(
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        cast(PlaylistSyncSettings, SimpleNamespace()),
        PlaylistPairs(schema_version=1, pairs=()),
    )
    issues: list[Issue] = []
    result, blocked = await planner._dedupe_side(
        occurrences,
        mode,  # type: ignore[arg-type]
        FOLLOWER,
        object(),  # type: ignore[arg-type]
        {},
        HashingBudget(),
        issues,
        projection,
    )
    return result, blocked, issues


async def test_projected_duplicate_remove_without_digest_blocks() -> None:
    projection = CopyProjection(
        copies=(
            _projected("a", "/storage/emulated/0/Music/A.flac", sha256=None),
            _projected("b", "/storage/emulated/0/Music/B.flac", sha256="b" * 64),
        )
    )
    occurrences = (
        _occurrence("a", "/storage/emulated/0/Music/A.flac", 2),
        _occurrence("b", "/storage/emulated/0/Music/B.flac", 3),
    )
    result, blocked, issues = await _dedupe("remove", projection, occurrences)
    assert blocked is True
    assert [issue.code for issue in issues] == ["duplicate_unverified"]
    assert result.occurrences == occurrences


async def test_projected_duplicate_report_without_digest_is_partial() -> None:
    projection = CopyProjection(
        copies=(
            _projected("a", "/storage/emulated/0/Music/A.flac", sha256=None),
            _projected("b", "/storage/emulated/0/Music/B.flac", sha256="b" * 64),
        )
    )
    occurrences = (
        _occurrence("a", "/storage/emulated/0/Music/A.flac", 2),
        _occurrence("b", "/storage/emulated/0/Music/B.flac", 3),
    )
    _result, blocked, issues = await _dedupe("report", projection, occurrences)
    assert blocked is False
    assert [issue.code for issue in issues] == ["duplicate_check_partial"]
    assert issues[0].blocking is False


async def test_projected_duplicate_uses_the_sealed_digest_without_reading() -> None:
    digest = "c" * 64
    projection = CopyProjection(
        copies=(
            _projected("a", "/storage/emulated/0/Music/A.flac", sha256=digest),
            _projected("b", "/storage/emulated/0/Music/B.flac", sha256=digest),
        )
    )
    occurrences = (
        _occurrence("a", "/storage/emulated/0/Music/A.flac", 2),
        _occurrence("b", "/storage/emulated/0/Music/B.flac", 3),
    )
    result, blocked, issues = await _dedupe("remove", projection, occurrences)
    assert blocked is False
    assert issues == []
    assert len(result.occurrences) == 1
    assert [duplicate.removed for duplicate in result.duplicates] == [True]
    assert result.duplicates[0].evidence == "full_sha256"


def _incomplete_pairs() -> PlaylistPairs:
    return to_playlist_pairs(
        PlaylistPairsConfig.model_validate(
            {
                "schema_version": 1,
                "pairs": [
                    {
                        "id": "incomplete",
                        "name": "Mix",
                        "source": "manual",
                        "matched_by": "manual",
                        "refs": {"pc": {"path": r"C:\Music\Playlists\Mix.m3u8", "name": "Mix"}},
                    }
                ],
            }
        )
    )


def test_incomplete_pair_is_selected_only_with_create_missing() -> None:
    from syncope.application.full_sync.deletion_planner import select_playlist_pairs

    devices = {PRIMARY.device_id: PRIMARY, FOLLOWER.device_id: FOLLOWER}
    without_create = select_playlist_pairs(
        _incomplete_pairs(),
        devices,
        PRIMARY.device_id,
        FOLLOWER.device_id,
        None,
    )
    assert without_create.pairs == ()
    assert without_create.locations == ()
    with_create = select_playlist_pairs(
        _incomplete_pairs(),
        devices,
        PRIMARY.device_id,
        FOLLOWER.device_id,
        None,
        create_missing=True,
    )
    assert [pair.id for pair in with_create.pairs] == ["incomplete"]
    assert [location.raw_path for location in with_create.locations] == [r"C:\Music\Playlists\Mix.m3u8"]
    assert with_create.skipped == ()


def test_incomplete_pair_with_unmanaged_ref_is_skipped_with_create_missing() -> None:
    from syncope.application.full_sync.deletion_planner import select_playlist_pairs

    pairs = to_playlist_pairs(
        PlaylistPairsConfig.model_validate(
            {
                "schema_version": 1,
                "pairs": [
                    {
                        "id": "outside",
                        "name": "Mix",
                        "source": "manual",
                        "matched_by": "manual",
                        "refs": {"pc": {"path": r"C:\Other\Mix.m3u8", "name": "Mix"}},
                    }
                ],
            }
        )
    )
    selected = select_playlist_pairs(
        pairs,
        {PRIMARY.device_id: PRIMARY, FOLLOWER.device_id: FOLLOWER},
        PRIMARY.device_id,
        FOLLOWER.device_id,
        None,
        create_missing=True,
    )
    assert selected.pairs == ()
    assert len(selected.skipped) == 1
    assert selected.skipped[0][0] == "outside"


def test_auto_playlist_pair_outside_managed_roots_is_skipped() -> None:
    from syncope.application.full_sync.deletion_planner import select_playlist_pairs

    pairs = to_playlist_pairs(
        PlaylistPairsConfig.model_validate(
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
