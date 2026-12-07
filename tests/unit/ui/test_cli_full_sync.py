"""Full-sync CLI confirm-deletes and preplan reservation wiring."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import syncope.main as application_cli
from factories.full_sync_plans import (
    NOW,
    PC,
    make_deletion_plan,
    make_full_sync_plan,
    make_target,
)
from syncope.application.dto.tasks import (
    FULL_SYNC_PAYLOAD_VERSION,
    FullSyncTaskContext,
    FullSyncTaskSummary,
    TaskId,
    TaskKind,
    TaskRecord,
    TaskState,
)
from syncope.application.full_sync.models import FullSyncUnlink, PlaylistDeletion
from syncope.domain.tracks.models import TrackId
from syncope.ui.cli.render.full_sync import format_full_sync_result, full_sync_plan_json

SAFE_PLAN = make_full_sync_plan(plan_id="a" * 32)
DELETING_PLAN = make_full_sync_plan(
    plan_id="b" * 32,
    deletion_plan=make_deletion_plan(
        unlinks=(
            FullSyncUnlink(
                track_id=TrackId("track-1"),
                target=make_target("phone", "/storage/emulated/0/Music/A.flac"),
            ),
        ),
        delete_track_ids=(TrackId("track-1"),),
    ),
)
PLAYLIST_DELETING_PLAN = make_full_sync_plan(
    plan_id="c" * 32,
    deletion_plan=replace(
        make_deletion_plan(),
        playlist_deletes=(
            PlaylistDeletion(
                pair_id="pair-1",
                manual=True,
                target=make_target("phone", "/storage/emulated/0/Music/Playlists/Mix.m3u8"),
                expected_pair_digest="a" * 64,
            ),
        ),
    ),
)
SUMMARY = FullSyncTaskSummary(
    actions_total=1,
    completed=1,
    failed=0,
    uncertain=0,
    complete=True,
    partial=False,
    duration_seconds=0.1,
    plan_id=SAFE_PLAN.plan_id,
)


class _Manager:
    def __init__(self, plan) -> None:
        self.result = plan
        self.preplanned = 0
        self.released = 0
        self.submitted = 0

    async def preplan_full_sync(self, plan_id, left, right, build):
        self.preplanned += 1
        assert plan_id
        return await build(SimpleNamespace(device_id=left), SimpleNamespace(device_id=right))

    def release_full_sync_preplan(self, plan_id) -> None:
        self.released += 1

    async def submit_full_sync(self, plan, left, right):
        self.submitted += 1
        return SimpleNamespace(task_id=TaskId(plan.plan_id))

    async def await_result(self, task_id):
        plan = self.result
        assert task_id == TaskId(plan.plan_id)
        record = TaskRecord(
            task_id=task_id,
            kind=TaskKind.FULL_SYNC,
            device_id=PC.device_id,
            state=TaskState.SUCCEEDED,
            version=3,
            created_at=NOW,
            updated_at=NOW,
            context=FullSyncTaskContext(
                left_device_id=plan.left_device_id,
                right_device_id=plan.right_device_id,
                plan_id=plan.plan_id,
                catalog_plan_id=plan.catalog_plan.plan_id,
                playlist_plan_id=plan.playlist_plan.plan_id,
                topology=plan.topology.value,
                scope_policy=plan.scope_policy.value,
            ),
            payload_version=FULL_SYNC_PAYLOAD_VERSION,
            summary=replace(SUMMARY, plan_id=plan.plan_id),
        )
        return SimpleNamespace(record=record)


class _Planner:
    def __init__(self, plan) -> None:
        self.result = plan
        self.calls = 0

    async def plan(self, **kwargs):
        self.calls += 1
        assert kwargs["plan_id"]
        return self.result


def _runtime(plan) -> SimpleNamespace:
    return SimpleNamespace(
        manager=_Manager(plan),
        full_sync_planner=_Planner(plan),
        config=SimpleNamespace(full_sync=SimpleNamespace(scope_policy="device")),
    )


def _invoke(monkeypatch, runtime, *extra: str):
    @asynccontextmanager
    async def opener(*args, **kwargs):
        del args, kwargs
        yield runtime

    monkeypatch.setattr(application_cli, "open_runtime", opener)
    return application_cli.main(
        [
            "sync",
            "run",
            "--left-device",
            PC.device_id.value,
            "--right-device",
            "phone",
            "--json",
            *extra,
        ]
    )


def test_sync_run_without_deletion_targets_needs_no_confirmation(monkeypatch, capsys) -> None:
    runtime = _runtime(SAFE_PLAN)
    assert _invoke(monkeypatch, runtime) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["kind"] == "full_sync"
    assert runtime.manager.preplanned == 1
    assert runtime.manager.submitted == 1
    assert runtime.manager.released == 0


def test_sync_run_with_deletion_targets_requires_confirm_deletes(monkeypatch, capsys) -> None:
    runtime = _runtime(DELETING_PLAN)
    assert _invoke(monkeypatch, runtime) == 2
    error = capsys.readouterr().err
    assert "sync_delete_confirmation_required" in error
    assert "--confirm-deletes" in error
    assert runtime.manager.preplanned == 1
    assert runtime.manager.released == 1
    assert runtime.manager.submitted == 0


def test_sync_run_with_deletion_targets_and_flag_executes(monkeypatch, capsys) -> None:
    runtime = _runtime(DELETING_PLAN)
    assert _invoke(monkeypatch, runtime, "--confirm-deletes") == 0
    assert runtime.manager.submitted == 1
    assert runtime.manager.released == 0


def test_playlist_delete_preview_and_confirmation(monkeypatch, capsys) -> None:
    runtime = _runtime(PLAYLIST_DELETING_PLAN)
    assert _invoke(monkeypatch, runtime) == 2
    error = capsys.readouterr().err
    assert "delete-playlist" in error
    assert "cleanup_only=false" in error
    assert "pair=pair-1" in error
    assert runtime.manager.released == 1
    assert runtime.manager.submitted == 0

    assert _invoke(monkeypatch, runtime, "--confirm-deletes") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["kind"] == "full_sync"
    assert runtime.manager.submitted == 1


def test_playlist_delete_json_preview_includes_pair_and_cleanup_only() -> None:
    payload = full_sync_plan_json(PLAYLIST_DELETING_PLAN)
    assert payload["playlist_deletes"] == [
        {
            "pair_id": "pair-1",
            "path": "/storage/emulated/0/Music/Playlists/Mix.m3u8",
            "cleanup_only": False,
        }
    ]


def test_full_sync_result_counts_playlist_deletes() -> None:
    record = TaskRecord(
        task_id=TaskId(PLAYLIST_DELETING_PLAN.plan_id),
        kind=TaskKind.FULL_SYNC,
        device_id=PC.device_id,
        state=TaskState.SUCCEEDED,
        version=3,
        created_at=NOW,
        updated_at=NOW,
        context=FullSyncTaskContext(
            left_device_id=PLAYLIST_DELETING_PLAN.left_device_id,
            right_device_id=PLAYLIST_DELETING_PLAN.right_device_id,
            plan_id=PLAYLIST_DELETING_PLAN.plan_id,
            catalog_plan_id=PLAYLIST_DELETING_PLAN.catalog_plan.plan_id,
            playlist_plan_id=PLAYLIST_DELETING_PLAN.playlist_plan.plan_id,
            topology=PLAYLIST_DELETING_PLAN.topology.value,
            scope_policy=PLAYLIST_DELETING_PLAN.scope_policy.value,
        ),
        payload_version=FULL_SYNC_PAYLOAD_VERSION,
        summary=replace(
            SUMMARY,
            actions_total=3,
            completed=3,
            plan_id=PLAYLIST_DELETING_PLAN.plan_id,
            playlist_deletes_done=2,
        ),
    )
    rendered = format_full_sync_result(record)
    assert "playlist_deletes=2" in rendered


def test_sync_run_requires_two_different_devices(monkeypatch, capsys) -> None:
    runtime = _runtime(SAFE_PLAN)

    @asynccontextmanager
    async def opener(*args, **kwargs):
        del args, kwargs
        yield runtime

    monkeypatch.setattr(application_cli, "open_runtime", opener)
    code = application_cli.main(
        [
            "sync",
            "run",
            "--left-device",
            "pc",
            "--right-device",
            "pc",
            "--json",
        ]
    )
    assert code == 2
    assert "two different devices" in capsys.readouterr().err
    assert runtime.full_sync_planner.calls == 0
