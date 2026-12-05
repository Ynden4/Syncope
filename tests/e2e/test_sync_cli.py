"""Subprocess acceptance for the sealed sync CLI without a physical Android."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from factories.devices import make_android_device, make_root, make_windows_device
from factories.paths import make_canonical, make_location
from factories.task_runtime import cli, migrate, write_config
from syncope.application.catalog_sync import compute_plan_fingerprint, encode_plan
from syncope.domain.sync.models import (
    FileStructureMode,
    FrozenSyncPlan,
    ResolvedSyncScope,
    SyncAction,
    SyncActionKind,
    SyncSlotScope,
    SyncTopology,
)

_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
_FP = "a" * 64


def _plan() -> FrozenSyncPlan:
    pc = make_windows_device(roots=(make_root(r"C:\Music", "music"),), target_root=make_root(r"C:\Music", "music"))
    phone = make_android_device(
        roots=(make_root("/storage/emulated/0/Music", "music"),),
        target_root=make_root("/storage/emulated/0/Music", "music"),
    )
    scope = ResolvedSyncScope(
        mode="all",
        slots=(
            SyncSlotScope(
                slot="music",
                left_roots=pc.roots,
                right_roots=phone.roots,
                left_target=pc.roots[0],
                right_target=phone.roots[0],
            ),
        ),
    )
    plan = FrozenSyncPlan(
        topology=SyncTopology.MASTER_PC,
        actions=(
            SyncAction(
                kind=SyncActionKind.COPY,
                path=make_canonical("music", "Artist/song.mp3"),
                source=make_location("pc", r"C:\Music\Artist\song.mp3"),
                target=make_location("phone", "/storage/emulated/0/Music/Artist/song.mp3"),
                expected_size=4,
                expected_modified_at=_NOW,
            ),
        ),
        conflicts=(),
        plan_id="c" * 32,
        created_at=_NOW,
        left_device_id=pc.device_id,
        right_device_id=phone.device_id,
        leader_device_id=pc.device_id,
        structure_mode=FileStructureMode.PRESERVE_TREE,
        scope=scope,
        config_fingerprint=_FP,
        left_fingerprint=_FP,
        right_fingerprint=_FP,
        plan_fingerprint="0" * 64,
        observations_complete=True,
    )
    return replace(plan, plan_fingerprint=compute_plan_fingerprint(plan))


def _seed_plan(database: Path, plan: FrozenSyncPlan) -> None:
    artifact = encode_plan(plan)
    digest = hashlib.sha256(artifact.encode("utf-8")).hexdigest()
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO task_journal (task_id, kind, device_id, state, version, payload_version, "
            "created_at, updated_at, context) VALUES ('plan-task', 'catalog_sync_plan', 'pc', 'succeeded', 3, 1, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, '{}')"
        )
        connection.execute(
            "INSERT INTO sync_plans (plan_id, plan_task_id, artifact, artifact_sha256) VALUES (?, 'plan-task', ?, ?)",
            (plan.plan_id, artifact, digest),
        )
        connection.execute(
            "INSERT INTO sync_steps (plan_id, action_index, state) VALUES (?, 0, 'pending')",
            (plan.plan_id,),
        )


def test_sync_help_and_invalid_plan_ids_create_no_tasks(tmp_path: Path) -> None:
    path = write_config(tmp_path / "runtime")
    migrate(path.parent / "journal.sqlite3")

    assert cli(path, "catalog", "sync", "plan", "--help").returncode == 0
    apply_help = cli(path, "catalog", "sync", "apply", "--help")
    assert apply_help.returncode == 0 and "--plan-id" in apply_help.stdout
    assert cli(path, "catalog", "sync", "inspect", "--help").returncode == 0
    assert cli(path, "sync", "plan", "--help").returncode == 2

    invalid = cli(path, "catalog", "sync", "apply", "--plan-id", "not-a-plan", "--json")
    assert invalid.returncode == 2, invalid.stderr
    assert json.loads(invalid.stdout)["error"]["type"] == "InvalidRequestError"
    unknown = cli(path, "catalog", "sync", "inspect", "--plan-id", "0" * 32, "--json")
    assert unknown.returncode == 2, unknown.stderr
    with sqlite3.connect(path.parent / "journal.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM task_journal").fetchone() == (0,)


def test_sync_plan_unknown_device_creates_no_task(tmp_path: Path) -> None:
    path = write_config(tmp_path / "runtime")
    migrate(path.parent / "journal.sqlite3")
    result = cli(path, "catalog", "sync", "plan", "--left-device", "pc", "--right-device", "missing", "--json")
    assert result.returncode == 2, result.stderr
    assert "unknown device" in result.stderr
    with sqlite3.connect(path.parent / "journal.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM task_journal").fetchone() == (0,)


def test_sync_inspect_reads_the_stored_plan_without_devices(tmp_path: Path) -> None:
    path = write_config(tmp_path / "runtime")
    database = path.parent / "journal.sqlite3"
    migrate(database)
    plan = _plan()
    _seed_plan(database, plan)

    result = cli(path, "catalog", "sync", "inspect", plan.plan_id, "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload == {
        "plan_id": plan.plan_id,
        "observations": [{"action_index": 0, "observation": None}],
    }


def test_sync_apply_unknown_plan_is_invalid_and_creates_no_task(tmp_path: Path) -> None:
    path = write_config(tmp_path / "runtime")
    migrate(path.parent / "journal.sqlite3")
    result = cli(path, "catalog", "sync", "apply", "--plan-id", "e" * 32, "--json")
    assert result.returncode == 2, result.stderr
    assert "unknown or unusable sync plan" in result.stderr
    with sqlite3.connect(path.parent / "journal.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM task_journal").fetchone() == (0,)
