"""Phase ordering and guarded deletion dispatch of a full-sync run."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from factories.devices import make_android_device, make_root, make_windows_device
from factories.paths import make_canonical
from syncope.application.catalog_sync.codec import compute_plan_fingerprint
from syncope.application.deletion.guards import GuardOutcome
from syncope.application.deletion.models import DeletionStepState, DeletionTarget, PlaylistGuard
from syncope.application.full_sync.deletion_executor import (
    DeletionExecutionReport,
    FullSyncDeletionExecutor,
)
from syncope.application.full_sync.models import (
    FullSyncActionKind,
    FullSyncDeletionPlan,
    FullSyncPhase,
    FullSyncPlan,
    FullSyncUnlink,
    full_sync_config_fingerprint,
)
from syncope.application.full_sync.orchestrator import FullSyncOrchestrator
from syncope.application.playlists.sync.models import FrozenPlaylistPlan
from syncope.config.models import ScopePolicy
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.sync.models import (
    FileStructureMode,
    FrozenSyncPlan,
    ResolvedSyncScope,
    SyncSlotScope,
    SyncTopology,
)
from syncope.domain.tracks.models import TrackId

NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
PC_ROOT = make_root(r"C:\Music", "music")
PHONE_ROOT = make_root("/storage/emulated/0/Music", "music")
PC = make_windows_device(roots=(PC_ROOT,), target_root=PC_ROOT)
PHONE = make_android_device(roots=(PHONE_ROOT,), target_root=PHONE_ROOT)
PHONE_SONG = DeviceLocation(PHONE.device_id, "/storage/emulated/0/Music/a.mp3")
PHONE_MIX = DeviceLocation(PHONE.device_id, "/storage/emulated/0/Music/Mix.m3u8")
DIGEST = "a" * 64


def _target(location: DeviceLocation) -> DeletionTarget:
    return DeletionTarget(
        location=location,
        expected=FilePrecondition(size=10, modified_at=NOW),
        sha256=DIGEST,
    )


def _catalog_plan() -> FrozenSyncPlan:
    scope = ResolvedSyncScope(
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
    plan = FrozenSyncPlan(
        topology=SyncTopology.MASTER_PC,
        actions=(),
        conflicts=(),
        plan_id="a" * 32,
        created_at=NOW,
        left_device_id=PC.device_id,
        right_device_id=PHONE.device_id,
        leader_device_id=PC.device_id,
        structure_mode=FileStructureMode.PRESERVE_TREE,
        scope=scope,
        config_fingerprint="b" * 64,
        left_fingerprint="c" * 64,
        right_fingerprint="d" * 64,
        plan_fingerprint="0" * 64,
        observations_complete=True,
    )
    return replace(plan, plan_fingerprint=compute_plan_fingerprint(plan))


def _playlist_plan() -> FrozenPlaylistPlan:
    return FrozenPlaylistPlan(
        plan_id=uuid4().hex,
        created_at=NOW,
        left_device_id=PC.device_id,
        right_device_id=PHONE.device_id,
        requested_pair_id=None,
        config_fingerprint="e" * 64,
        schema_version=3,
        algorithm_version=3,
    )


def _full_plan(*, with_deletion: bool) -> FullSyncPlan:
    catalog = _catalog_plan()
    playlist = _playlist_plan()
    deletion = FullSyncDeletionPlan(
        topology=SyncTopology.MASTER_PC,
        scope_policy=ScopePolicy.DEVICE,
        unlinks=(FullSyncUnlink(track_id=TrackId("track-1"), target=_target(PHONE_SONG)),) if with_deletion else (),
        playlist_purges=(
            (PlaylistGuard(original=_target(PHONE_MIX), output=b"#EXTM3U\n", removed_lines=(2,)),)
            if with_deletion
            else ()
        ),
        catalog_delete_track_ids=(TrackId("track-1"),) if with_deletion else (),
        preserved_tracks=(),
        warnings=(),
        config_fingerprint="9" * 64,
    )
    return FullSyncPlan(
        plan_id=catalog.plan_id,
        created_at=NOW,
        left_device_id=PC.device_id,
        right_device_id=PHONE.device_id,
        topology=SyncTopology.MASTER_PC,
        scope_policy=ScopePolicy.DEVICE,
        catalog_plan=catalog,
        playlist_plan=playlist,
        deletion_plan=deletion,
        config_fingerprint=full_sync_config_fingerprint(
            catalog.config_fingerprint,
            playlist.config_fingerprint,
            deletion.config_fingerprint,
            ScopePolicy.DEVICE,
        ),
    )


class _FakeDeletionExecutor:
    def __init__(self, report: DeletionExecutionReport | None = None) -> None:
        self.calls = 0
        self.report = report if report is not None else DeletionExecutionReport()

    async def execute(
        self,
        plan,
        *,
        on_action=None,
        is_stopping=lambda: False,
        finalize_database=None,
    ):
        del plan, on_action, is_stopping
        self.calls += 1
        if finalize_database is not None and self.report.ok:
            deleted = await finalize_database()
            return DeletionExecutionReport(deleted_tracks=deleted)
        return self.report


async def test_phases_run_in_order_and_database_cleanup_runs_last() -> None:
    events: list[str] = []
    deletion = _FakeDeletionExecutor()
    orchestrator = FullSyncOrchestrator(deletion)  # type: ignore[arg-type]
    report = await orchestrator.run(
        _full_plan(with_deletion=True),
        run_catalog_copy=lambda: _record(events, "catalog_copy"),
        run_playlist_write=lambda: _record(events, "playlist_write"),
        run_database_cleanup=lambda: _record(events, "database_cleanup"),
    )
    assert report.ok
    assert events == ["catalog_copy", "playlist_write", "database_cleanup"]
    assert deletion.calls == 1
    assert FullSyncPhase.COMPLETE in report.completed_phases


async def _record(events: list[str], name: str) -> None:
    events.append(name)


async def test_stop_before_destructive_phase_preserves_everything() -> None:
    events: list[str] = []
    deletion = _FakeDeletionExecutor()
    orchestrator = FullSyncOrchestrator(deletion)  # type: ignore[arg-type]
    stopped = False

    async def catalog() -> None:
        events.append("catalog_copy")

    async def playlist() -> None:
        events.append("playlist_write")
        nonlocal stopped
        stopped = True

    report = await orchestrator.run(
        _full_plan(with_deletion=True),
        run_catalog_copy=catalog,
        run_playlist_write=playlist,
        run_database_cleanup=lambda: _record(events, "database_cleanup"),
        is_stopping=lambda: stopped,
    )
    assert report.stopped
    assert not report.ok
    assert events == ["catalog_copy", "playlist_write"]
    assert deletion.calls == 0


async def test_deletion_failure_skips_database_cleanup() -> None:
    events: list[str] = []
    deletion = _FakeDeletionExecutor(
        DeletionExecutionReport(unlinks=(GuardOutcome(DeletionStepState.FAILED, "deletion_stale_plan"),))
    )
    orchestrator = FullSyncOrchestrator(deletion)  # type: ignore[arg-type]
    report = await orchestrator.run(
        _full_plan(with_deletion=True),
        run_catalog_copy=lambda: _record(events, "catalog_copy"),
        run_playlist_write=lambda: _record(events, "playlist_write"),
        run_database_cleanup=lambda: _record(events, "database_cleanup"),
    )
    assert report.error is not None
    assert events == ["catalog_copy", "playlist_write"]


async def test_failed_playlist_delete_stops_before_database_cleanup() -> None:
    events: list[str] = []
    deletion = _FakeDeletionExecutor(
        DeletionExecutionReport(playlist_deletes=(GuardOutcome(DeletionStepState.FAILED, "deletion_stale_plan"),))
    )
    assert deletion.report.failed == 1
    assert not deletion.report.ok
    orchestrator = FullSyncOrchestrator(deletion)  # type: ignore[arg-type]
    report = await orchestrator.run(
        _full_plan(with_deletion=True),
        run_catalog_copy=lambda: _record(events, "catalog_copy"),
        run_playlist_write=lambda: _record(events, "playlist_write"),
        run_database_cleanup=lambda: _record(events, "database_cleanup"),
    )
    assert report.error is not None
    assert report.error.code == "full_sync_delete_failed"
    assert events == ["catalog_copy", "playlist_write"]


async def test_run_report_counts_playlist_deletes() -> None:
    deletion = _FakeDeletionExecutor(
        DeletionExecutionReport(
            playlist_deletes=(
                GuardOutcome(DeletionStepState.DONE),
                GuardOutcome(DeletionStepState.DONE),
            )
        )
    )
    orchestrator = FullSyncOrchestrator(deletion)  # type: ignore[arg-type]
    report = await orchestrator.run(
        _full_plan(with_deletion=True),
        run_catalog_copy=lambda: _record([], "catalog_copy"),
        run_playlist_write=lambda: _record([], "playlist_write"),
        run_database_cleanup=lambda: _record([], "database_cleanup"),
    )
    assert report.ok
    assert report.playlist_deletes == 2


async def test_phase_lifecycle_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    logging.getLogger("syncope.application.full_sync.orchestrator").disabled = False
    caplog.set_level(logging.INFO, logger="syncope")
    orchestrator = FullSyncOrchestrator(_FakeDeletionExecutor())  # type: ignore[arg-type]
    report = await orchestrator.run(
        _full_plan(with_deletion=True),
        run_catalog_copy=lambda: _record([], "catalog_copy"),
        run_playlist_write=lambda: _record([], "playlist_write"),
        run_database_cleanup=lambda: _record([], "database_cleanup"),
    )
    assert report.ok
    messages = [item.getMessage() for item in caplog.records if item.name.startswith("syncope")]
    assert messages == [
        "full sync phase started phase=catalog_copy",
        "full sync phase completed phase=catalog_copy",
        "full sync phase started phase=playlist_write",
        "full sync phase completed phase=playlist_write",
        "full sync phase started phase=omni_delete",
        "full sync phase completed phase=omni_delete",
        "full sync phase started phase=database_cleanup",
        "full sync phase completed phase=database_cleanup",
        "full sync phase started phase=complete",
        "full sync phase completed phase=complete",
    ]


async def test_stop_is_logged_before_omni_delete(caplog: pytest.LogCaptureFixture) -> None:
    logging.getLogger("syncope.application.full_sync.orchestrator").disabled = False
    caplog.set_level(logging.INFO, logger="syncope")
    stopped = False

    async def playlist() -> None:
        nonlocal stopped
        stopped = True

    report = await FullSyncOrchestrator(_FakeDeletionExecutor()).run(  # type: ignore[arg-type]
        _full_plan(with_deletion=True),
        run_catalog_copy=lambda: _record([], "catalog_copy"),
        run_playlist_write=playlist,
        run_database_cleanup=lambda: _record([], "database_cleanup"),
        is_stopping=lambda: stopped,
    )
    assert report.stopped
    messages = [item.getMessage() for item in caplog.records if item.name.startswith("syncope")]
    assert "full sync stopped before phase=omni_delete" in messages
    assert "full sync phase started phase=omni_delete" not in messages


async def test_failure_is_logged_and_skips_cleanup(caplog: pytest.LogCaptureFixture) -> None:
    logging.getLogger("syncope.application.full_sync.orchestrator").disabled = False
    caplog.set_level(logging.INFO, logger="syncope")
    deletion = _FakeDeletionExecutor(
        DeletionExecutionReport(unlinks=(GuardOutcome(DeletionStepState.FAILED, "deletion_stale_plan"),))
    )
    report = await FullSyncOrchestrator(deletion).run(  # type: ignore[arg-type]
        _full_plan(with_deletion=True),
        run_catalog_copy=lambda: _record([], "catalog_copy"),
        run_playlist_write=lambda: _record([], "playlist_write"),
        run_database_cleanup=lambda: _record([], "database_cleanup"),
    )
    assert report.error is not None
    messages = [item.getMessage() for item in caplog.records if item.name.startswith("syncope")]
    assert "full sync phase failed phase=omni_delete code=full_sync_delete_failed" in messages
    assert "full sync phase started phase=database_cleanup" not in messages


class _FakeGuards:
    def __init__(self) -> None:
        self.events: list[tuple[str, int]] = []

    async def rewrite(self, guard):
        self.events.append(("purge", guard.removed_lines[0]))
        return GuardOutcome(DeletionStepState.DONE)

    async def unlink(self, target):
        self.events.append(("unlink", target.expected.size if target.expected else 0))
        return GuardOutcome(DeletionStepState.DONE)


async def test_purges_execute_before_audio_unlinks() -> None:
    guards = _FakeGuards()
    executor = FullSyncDeletionExecutor({}, guards=guards)  # type: ignore[arg-type]
    actions: list[tuple[FullSyncActionKind, int]] = []

    async def on_action(kind, index, outcome):
        del outcome
        actions.append((kind, index))

    plan = _full_plan(with_deletion=True).deletion_plan
    report = await executor.execute(plan, on_action=on_action)
    assert report.ok
    assert [name for name, _ in guards.events] == ["purge", "unlink"]
    assert actions == [
        (FullSyncActionKind.PLAYLIST_PURGE, 0),
        (FullSyncActionKind.PLAYLIST_PURGE, 0),
        (FullSyncActionKind.AUDIO_UNLINK, 0),
        (FullSyncActionKind.AUDIO_UNLINK, 0),
    ]


def test_plan_id_is_stable_for_orchestration() -> None:
    assert _full_plan(with_deletion=False).plan_id == "a" * 32


def test_deletion_target_is_exported() -> None:
    assert _target(PHONE_SONG).location.device_id == DeviceId("phone")


__all__ = ["make_canonical", "pytest"]
