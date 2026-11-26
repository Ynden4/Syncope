"""Versioned playlist sync task payload codecs."""

from __future__ import annotations

import pytest

from syncope.application.dto.serialization import (
    context_from_dict,
    context_to_dict,
    progress_from_dict,
    progress_to_dict,
    summary_from_dict,
    summary_to_dict,
)
from syncope.application.dto.tasks import (
    PLAYLIST_SYNC_PAYLOAD_VERSION,
    PlaylistSyncDiagnostic,
    PlaylistSyncTaskContext,
    PlaylistSyncTaskProgress,
    PlaylistSyncTaskSummary,
    TaskKind,
)
from syncope.application.errors import InvalidTaskDataError
from syncope.domain.devices.models import DeviceId


def context(
    *,
    pair_id: str | None = None,
    plan_id: str | None = None,
    save: bool = False,
) -> PlaylistSyncTaskContext:
    return PlaylistSyncTaskContext(
        left_device_id=DeviceId("pc"),
        right_device_id=DeviceId("phone"),
        pair_id=pair_id,
        plan_id=plan_id,
        save=save,
    )


def test_task_kinds_use_the_playlist_sync_payload_version() -> None:
    assert TaskKind.PLAYLIST_DISCOVER.payload_version == PLAYLIST_SYNC_PAYLOAD_VERSION
    assert TaskKind.PLAYLIST_SYNC_PLAN.payload_version == PLAYLIST_SYNC_PAYLOAD_VERSION
    assert TaskKind.PLAYLIST_SYNC_APPLY.payload_version == PLAYLIST_SYNC_PAYLOAD_VERSION


def test_plan_context_round_trips_with_exact_keys() -> None:
    value = context(pair_id="pair-1")
    payload = context_to_dict(value)
    assert set(payload) == {"v", "left_device_id", "right_device_id", "pair_id", "plan_id", "save"}
    assert "output_utf8" not in payload
    assert context_from_dict(payload, kind=TaskKind.PLAYLIST_SYNC_PLAN) == value


def test_discovery_context_uses_save_true() -> None:
    value = context(save=True)
    assert context_from_dict(context_to_dict(value), kind=TaskKind.PLAYLIST_DISCOVER) == value


def test_apply_context_carries_the_plan_id() -> None:
    value = context(plan_id="0" * 32)
    assert context_from_dict(context_to_dict(value), kind=TaskKind.PLAYLIST_SYNC_APPLY) == value


def test_sync_progress_round_trips_with_exact_keys() -> None:
    progress = PlaylistSyncTaskProgress(
        pairs_total=3,
        writes_total=4,
        writes_done=1,
        blocked_pairs=1,
        duplicates_reported=2,
        duplicates_removed=1,
        failed=1,
        uncertain=0,
    )
    payload = progress_to_dict(progress)
    assert set(payload) == {"v", "pairs", "blocked", "writes", "done", "failed", "uncertain", "duplicates", "removed"}
    assert progress_from_dict(payload, kind=TaskKind.PLAYLIST_SYNC_PLAN) == progress


def test_sync_summary_round_trips_without_output_text_or_plan_digest() -> None:
    summary = PlaylistSyncTaskSummary(
        pairs_total=2,
        writes_total=3,
        writes_done=3,
        blocked_pairs=0,
        duplicates_reported=1,
        duplicates_removed=1,
        merge_removed=1,
        complete=True,
        duration_seconds=1.5,
        requires_new_plan=False,
        diagnostics=(PlaylistSyncDiagnostic("playlist_missing", "pc", 2, "missing"),),
    )
    payload = summary_to_dict(summary)
    assert "output_utf8" not in payload
    assert "plan_sha256" not in payload
    assert set(payload) >= {
        "pairs",
        "blocked",
        "writes",
        "done",
        "failed",
        "uncertain",
        "duplicates",
        "removed",
        "complete",
        "requires_new_plan",
    }
    decoded = summary_from_dict(payload, kind=TaskKind.PLAYLIST_SYNC_PLAN)
    assert decoded.pairs_total == summary.pairs_total
    assert decoded.complete is True
    assert decoded.requires_new_plan is False
    assert decoded.diagnostics == summary.diagnostics


def test_unknown_payload_version_is_rejected() -> None:
    payload = context_to_dict(context())
    payload["v"] = 99
    with pytest.raises(InvalidTaskDataError):
        context_from_dict(payload, kind=TaskKind.PLAYLIST_SYNC_PLAN)
