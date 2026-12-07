"""Runtime composition and migration wiring for full sync."""

from __future__ import annotations


class _Lease:
    def __init__(self, device: object) -> None:
        self.device = device

    async def aclose(self) -> None:
        return None


class _Provider:
    def __init__(self, entries: dict) -> None:
        self.entries = entries

    def unavailable_reason(self, entry: object) -> None:
        return None

    async def acquire(self, entry: object) -> _Lease:
        return _Lease(entry.device)


class _Registry:
    def __init__(self, entries: dict) -> None:
        self.entries = entries

    def get(self, device_id):
        return self.entries[device_id.value]


class _SyncExecutor:
    async def execute(self, plan, *, task_id, **kwargs):
        from syncope.application.catalog_sync.executor import SyncExecutionResult

        del plan, task_id, kwargs
        return SyncExecutionResult(plan_id="a" * 32, steps=(), completed=0)


class _PlaylistService:
    async def prepare(self, left, right, pair_id, *, pair_ids=None):
        del left, right, pair_id
        raise AssertionError("live scope validation is overridden")


class _Reads:
    pass


class _Service:
    pass


async def _seed(database, plan) -> None:
    from sqlalchemy import text

    from syncope.application.dto.tasks import TaskId

    task_id = TaskId(plan.plan_id)
    async with database.engine.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO task_journal (task_id, kind, device_id, state, version, payload_version, "
                "created_at, updated_at, context) VALUES (:task_id, 'full_sync', 'pc', 'pending', 1, 1, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, '{}')"
            ),
            {"task_id": task_id.value},
        )
    async with database.unit_of_work() as uow:
        await uow.sync.save(task_id, plan.catalog_plan)
        await uow.playlist_sync.save(task_id, plan.playlist_plan)
        assert await uow.sync.claim_for_full_sync(
            plan.catalog_plan.plan_id, task_id, plan.catalog_plan.ledger_action_count
        )
        assert await uow.playlist_sync.claim_for_full_sync(
            plan.playlist_plan.plan_id, task_id, len(plan.playlist_plan.writes)
        )
        await uow.full_sync.create(task_id, plan)
        await uow.commit()


async def test_live_validation_passes_the_missing_entry_mode() -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    from factories.full_sync_plans import PC, PHONE, make_deletion_plan, make_full_sync_plan
    from syncope.application.dto.tasks import FullSyncTaskContext
    from syncope.application.full_sync.deletion_planner import (
        deletion_config_fingerprint,
        select_playlist_pairs,
    )
    from syncope.application.full_sync.service import FullSyncTaskService
    from syncope.application.settings.policies import DeletionPlaylistsPolicy, FullSyncSettings
    from syncope.config.models import (
        DeletionPlaylistsConfig,
        MissingEntriesMode,
        MissingPlaylistsMode,
        ScopePolicy,
    )
    from syncope.config.pairs import PlaylistPairsConfig

    plan = make_full_sync_plan(plan_id="a" * 32)
    selected = select_playlist_pairs(
        PlaylistPairsConfig(schema_version=1),
        {PC.device_id: PC, PHONE.device_id: PHONE},
        PC.device_id,
        PHONE.device_id,
        None,
    )
    fingerprint = deletion_config_fingerprint(
        plan=plan.catalog_plan,
        selected=selected,
        policy=DeletionPlaylistsConfig(),
        scope_policy=ScopePolicy.DEVICE,
        missing_playlists=MissingPlaylistsMode.KEEP,
    )
    plan = make_full_sync_plan(
        catalog_plan=plan.catalog_plan,
        playlist_plan=plan.playlist_plan,
        deletion_plan=replace(make_deletion_plan(), config_fingerprint=fingerprint),
    )

    class Catalog:
        async def prepare(self, left, right, *, slot, pair_id, plan_id):
            del left, right, slot, pair_id, plan_id
            return SimpleNamespace(config_fingerprint=plan.catalog_plan.config_fingerprint)

    class Playlists:
        def __init__(self) -> None:
            self.modes: list[object] = []

        async def prepare(self, left, right, pair_id, *, pair_ids=None, missing_entries_mode=None):
            del left, right, pair_id, pair_ids
            self.modes.append(missing_entries_mode)
            return SimpleNamespace(config_fingerprint=plan.playlist_plan.config_fingerprint)

    service = object.__new__(FullSyncTaskService)
    service._catalog = Catalog()
    service._playlist_service = Playlists()
    service._playlist_pairs = PlaylistPairsConfig(schema_version=1)
    service._deletion_policy = DeletionPlaylistsConfig()
    service._playlist_create_missing = False
    service._pair_store = None
    service._settings = FullSyncSettings(
        scope_policy=ScopePolicy.DEVICE,
        missing_entries=MissingEntriesMode.REPORT,
        missing_playlists=MissingPlaylistsMode.KEEP,
        playlists_create_missing=False,
        deletion_playlists=DeletionPlaylistsPolicy(purge=False, unsupported="block"),
    )
    context = FullSyncTaskContext(
        left_device_id=PC.device_id,
        right_device_id=PHONE.device_id,
        plan_id=plan.plan_id,
        catalog_plan_id=plan.catalog_plan.plan_id,
        playlist_plan_id=plan.playlist_plan.plan_id,
        topology=plan.topology.value,
        scope_policy=plan.scope_policy.value,
    )
    await service._validate_live_scope(
        plan,
        SimpleNamespace(device_id=PC.device_id, device=PC),
        SimpleNamespace(device_id=PHONE.device_id, device=PHONE),
        context,
    )
    assert service._playlist_service.modes == [MissingEntriesMode.REPORT]


async def test_changed_playlist_pair_digest_blocks_before_apply() -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    import pytest

    from factories.full_sync_plans import (
        PC,
        PHONE,
        PHONE_PLAYLIST,
        make_deletion_plan,
        make_full_sync_plan,
        make_target,
    )
    from syncope.application.dto.tasks import FullSyncTaskContext
    from syncope.application.full_sync.errors import FullSyncApplyError
    from syncope.application.full_sync.models import PlaylistDeletion
    from syncope.application.full_sync.service import FullSyncTaskService
    from syncope.config.pairs import PlaylistPairConfig, PlaylistPairsConfig
    from syncope.config.pairs_store import playlist_pair_digest

    source_pair = PlaylistPairConfig.model_validate(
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
    )
    deletion = replace(
        make_deletion_plan(),
        playlist_deletes=(
            PlaylistDeletion(
                pair_id="pair-1",
                manual=True,
                target=make_target("phone", PHONE_PLAYLIST),
                expected_pair_digest=playlist_pair_digest(source_pair),
            ),
        ),
    )
    plan = make_full_sync_plan(deletion_plan=deletion, plan_id="d" * 32)

    class Catalog:
        async def prepare(self, left, right, *, slot, pair_id, plan_id):
            del left, right, slot, pair_id, plan_id
            return SimpleNamespace(config_fingerprint=plan.catalog_plan.config_fingerprint)

    class Playlists:
        async def prepare(self, left, right, pair_id, *, pair_ids=None, missing_entries_mode=None):
            del left, right, pair_id, pair_ids, missing_entries_mode
            return SimpleNamespace(config_fingerprint=plan.playlist_plan.config_fingerprint)

    service = object.__new__(FullSyncTaskService)
    service._catalog = Catalog()
    service._playlist_service = Playlists()
    service._playlist_pairs = PlaylistPairsConfig(schema_version=1, pairs=(source_pair,))
    service._deletion_policy = None
    service._playlist_create_missing = False
    service._pair_store = None
    service._settings = None
    context = FullSyncTaskContext(
        left_device_id=PC.device_id,
        right_device_id=PHONE.device_id,
        plan_id=plan.plan_id,
        catalog_plan_id=plan.catalog_plan.plan_id,
        playlist_plan_id=plan.playlist_plan.plan_id,
        topology=plan.topology.value,
        scope_policy=plan.scope_policy.value,
    )
    await service._validate_live_scope(
        plan,
        SimpleNamespace(device_id=PC.device_id, device=PC),
        SimpleNamespace(device_id=PHONE.device_id, device=PHONE),
        context,
    )

    changed = replace(
        plan,
        deletion_plan=replace(
            plan.deletion_plan,
            playlist_deletes=(replace(deletion.playlist_deletes[0], expected_pair_digest="f" * 64),),
        ),
    )
    with pytest.raises(FullSyncApplyError) as error:
        await service._validate_live_scope(
            changed,
            SimpleNamespace(device_id=PC.device_id, device=PC),
            SimpleNamespace(device_id=PHONE.device_id, device=PHONE),
            context,
        )
    assert error.value.code == "full_sync_playlist_config_conflict"


async def test_changed_missing_playlists_mode_makes_the_plan_stale() -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    import pytest

    from factories.full_sync_plans import PC, PHONE, make_deletion_plan, make_full_sync_plan
    from syncope.application.dto.tasks import FullSyncTaskContext
    from syncope.application.full_sync.deletion_planner import (
        deletion_config_fingerprint,
        select_playlist_pairs,
    )
    from syncope.application.full_sync.errors import FullSyncApplyError
    from syncope.application.full_sync.service import FullSyncTaskService
    from syncope.application.settings.policies import DeletionPlaylistsPolicy, FullSyncSettings
    from syncope.config.models import (
        DeletionPlaylistsConfig,
        MissingEntriesMode,
        MissingPlaylistsMode,
        ScopePolicy,
    )
    from syncope.config.pairs import PlaylistPairsConfig

    plan = make_full_sync_plan(plan_id="a" * 32)
    selected = select_playlist_pairs(
        PlaylistPairsConfig(schema_version=1),
        {PC.device_id: PC, PHONE.device_id: PHONE},
        PC.device_id,
        PHONE.device_id,
        None,
    )
    fingerprint = deletion_config_fingerprint(
        plan=plan.catalog_plan,
        selected=selected,
        policy=DeletionPlaylistsConfig(),
        scope_policy=ScopePolicy.DEVICE,
        missing_playlists=MissingPlaylistsMode.KEEP,
    )
    plan = make_full_sync_plan(
        catalog_plan=plan.catalog_plan,
        playlist_plan=plan.playlist_plan,
        deletion_plan=replace(make_deletion_plan(), config_fingerprint=fingerprint),
    )

    class Catalog:
        async def prepare(self, left, right, *, slot, pair_id, plan_id):
            del left, right, slot, pair_id, plan_id
            return SimpleNamespace(config_fingerprint=plan.catalog_plan.config_fingerprint)

    class Playlists:
        async def prepare(self, left, right, pair_id, *, pair_ids=None, missing_entries_mode=None):
            del left, right, pair_id, pair_ids, missing_entries_mode
            return SimpleNamespace(config_fingerprint=plan.playlist_plan.config_fingerprint)

    service = object.__new__(FullSyncTaskService)
    service._catalog = Catalog()
    service._playlist_service = Playlists()
    service._playlist_pairs = PlaylistPairsConfig(schema_version=1)
    service._deletion_policy = DeletionPlaylistsConfig()
    service._playlist_create_missing = False
    service._pair_store = None
    service._settings = FullSyncSettings(
        scope_policy=ScopePolicy.DEVICE,
        missing_entries=MissingEntriesMode.OFF,
        missing_playlists=MissingPlaylistsMode.DELETE,
        playlists_create_missing=False,
        deletion_playlists=DeletionPlaylistsPolicy(purge=False, unsupported="block"),
    )
    context = FullSyncTaskContext(
        left_device_id=PC.device_id,
        right_device_id=PHONE.device_id,
        plan_id=plan.plan_id,
        catalog_plan_id=plan.catalog_plan.plan_id,
        playlist_plan_id=plan.playlist_plan.plan_id,
        topology=plan.topology.value,
        scope_policy=plan.scope_policy.value,
    )
    with pytest.raises(FullSyncApplyError) as error:
        await service._validate_live_scope(
            plan,
            SimpleNamespace(device_id=PC.device_id, device=PC),
            SimpleNamespace(device_id=PHONE.device_id, device=PHONE),
            context,
        )
    assert error.value.code == "full_sync_stale_plan"


async def test_full_sync_service_completes_the_ledger(database) -> None:
    from types import SimpleNamespace

    from factories.full_sync_plans import make_full_sync_plan
    from syncope.application.dto.tasks import FullSyncTaskContext, TaskId
    from syncope.application.full_sync.service import FullSyncTaskService

    plan = make_full_sync_plan(plan_id="a" * 32)
    await _seed(database, plan)
    entries = {
        "pc": SimpleNamespace(device_id=plan.left_device_id, device=SimpleNamespace(kind="windows")),
        "phone": SimpleNamespace(device_id=plan.right_device_id, device=SimpleNamespace(kind="android")),
    }

    class Service(FullSyncTaskService):
        async def _validate_live_scope(self, plan, left, right, context):
            del plan, left, right, context

    service = Service(
        _Registry(entries),
        _Provider(entries),
        database.unit_of_work,
        None,  # type: ignore[arg-type]
        _SyncExecutor(),  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        _Reads(),  # type: ignore[arg-type]
        None,
        None,
    )
    context = FullSyncTaskContext(
        left_device_id=plan.left_device_id,
        right_device_id=plan.right_device_id,
        plan_id=plan.plan_id,
        catalog_plan_id=plan.catalog_plan.plan_id,
        playlist_plan_id=plan.playlist_plan.plan_id,
        topology=plan.topology.value,
        scope_policy=plan.scope_policy.value,
    )
    progress: list[object] = []
    outcome = await service.execute(
        TaskId(plan.plan_id),
        context,
        on_progress=progress.append,
        is_stopping=lambda: False,
    )
    assert outcome.error is None
    assert outcome.summary.complete is True
    async with database.unit_of_work() as uow:
        stored = await uow.full_sync.get(TaskId(plan.plan_id))
    assert stored is not None
    assert stored.state == "succeeded"
    assert all(action.state.value == "done" for action in stored.actions)


async def test_database_cleanup_merges_a_stale_copy_target_owner(database) -> None:
    from types import SimpleNamespace

    from factories.full_sync_plans import (
        PC,
        PHONE,
        make_catalog_plan,
        make_copy_action,
        make_deletion_plan,
        make_full_sync_plan,
    )
    from factories.paths import make_location
    from factories.playlists import make_playlist
    from factories.tracks import make_track, make_track_list
    from syncope.application.dto.tasks import TaskId
    from syncope.application.full_sync.ledger import planned_actions
    from syncope.application.full_sync.models import FullSyncActionState, FullSyncPhase
    from syncope.application.full_sync.service import FullSyncTaskService
    from syncope.domain.paths.models import location_keys
    from syncope.domain.playlists.filters import PlaylistQuery
    from syncope.domain.sync.models import FileEvidence
    from syncope.domain.tracks.filters import TrackIdFilter, TrackQuery
    from syncope.domain.tracks.models import TrackId

    source_path = r"C:\Music\A.flac"
    target_path = "/storage/emulated/0/Music/A.flac"
    source2_path = r"C:\Music\B.flac"
    target2_path = "/storage/emulated/0/Music/B.flac"
    source = make_track(
        filename="A.flac",
        track_id=TrackId("source"),
        locations=frozenset({make_location("pc", source_path)}),
    )
    stale = make_track(
        filename="A.flac",
        track_id=TrackId("stale"),
        locations=frozenset({make_location("phone", target_path)}),
    )
    source2 = make_track(
        filename="B.flac",
        track_id=TrackId("source2"),
        locations=frozenset({make_location("pc", source2_path)}),
    )
    stale2 = make_track(
        filename="B.flac",
        track_id=TrackId("stale2"),
        locations=frozenset({make_location("phone", target2_path)}),
    )
    playlist = make_playlist(tracks=make_track_list(stale, stale2))
    async with database.unit_of_work() as uow:
        await uow.tracks.add_tracks([source, stale, source2, stale2])
        await uow.playlists.add_playlists([playlist])
        await uow.commit()

    plan = make_full_sync_plan(
        catalog_plan=make_catalog_plan(
            make_copy_action(source_path, target_path),
            make_copy_action(source2_path, target2_path),
            plan_id="a" * 32,
        ),
        deletion_plan=make_deletion_plan(merged_track_ids=(stale.track_id, stale2.track_id)),
    )
    states = {
        action.index: FullSyncActionState.DONE
        for action in planned_actions(plan)
        if action.phase is not FullSyncPhase.DATABASE_CLEANUP
    }

    class _Evidence:
        async def observe(self, transport, device, locations):
            del transport, device
            return tuple(
                FileEvidence(location=location, size=4, modified_at=plan.created_at, sha256=None)
                for location in locations
            )

    service = object.__new__(FullSyncTaskService)
    service._uow_factory = database.unit_of_work
    service._playlist_pairs = None
    service._deletion_policy = None
    service._evidence = _Evidence()
    service._clock = lambda: plan.created_at
    devices = {
        PC.device_id: (SimpleNamespace(device=PC), object()),
        PHONE.device_id: (SimpleNamespace(device=PHONE), object()),
    }
    deleted = await service._database_cleanup(
        plan,
        TaskId(plan.plan_id),
        devices,
        states,
        SimpleNamespace(device_id=PC.device_id),
        SimpleNamespace(device_id=PHONE.device_id),
    )
    assert deleted == 2
    target_key = location_keys(make_location("phone", target_path)).path_key
    target2_key = location_keys(make_location("phone", target2_path)).path_key
    async with database.unit_of_work() as uow:
        owners = await uow.catalog.lookup_locations([(PHONE.device_id, target_key), (PHONE.device_id, target2_key)])
        playlists = await uow.playlists.find(PlaylistQuery())
        stale_lookup = await uow.tracks.find(TrackQuery(filters=(TrackIdFilter(stale.track_id),)))
    assert owners
    assert owners[(PHONE.device_id.value, target_key)].track_id == source.track_id
    assert owners[(PHONE.device_id.value, target2_key)].track_id == source2.track_id
    stored = next(iter(playlists))
    assert [track.track_id for track in stored.tracks] == [source.track_id, source2.track_id]
    assert tuple(stale_lookup) == ()
