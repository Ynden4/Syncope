"""Full-sync task DTOs, payload serialization and action ordering."""

from __future__ import annotations

import pytest

from factories.full_sync_plans import (
    NOW,
    PC,
    PHONE,
    PHONE_PLAYLIST,
    make_catalog_plan,
    make_copy_action,
    make_deletion_plan,
    make_full_sync_plan,
    make_target,
)
from syncope.application.deletion.models import PlaylistGuard
from syncope.application.dto.serialization import (
    context_from_dict,
    context_to_dict,
    progress_from_dict,
    progress_to_dict,
    summary_from_dict,
    summary_to_dict,
)
from syncope.application.dto.tasks import (
    FULL_SYNC_PAYLOAD_VERSION,
    FullSyncTaskContext,
    FullSyncTaskProgress,
    FullSyncTaskSummary,
    FullSyncTaskWarning,
    TaskId,
    TaskKind,
    TaskRecord,
    TaskState,
)
from syncope.application.full_sync.ledger import planned_actions
from syncope.application.full_sync.models import (
    FullSyncActionKind,
    FullSyncPhase,
    FullSyncUnlink,
)
from syncope.domain.tracks.models import TrackId


def _context() -> FullSyncTaskContext:
    return FullSyncTaskContext(
        left_device_id=PC.device_id,
        right_device_id=PHONE.device_id,
        plan_id="a" * 32,
        catalog_plan_id="b" * 32,
        playlist_plan_id="c" * 32,
        topology="master_pc",
        scope_policy="device",
        slot="music",
        pair_id=None,
        playlist_pair_id="mix",
    )


def _progress() -> FullSyncTaskProgress:
    return FullSyncTaskProgress(
        actions_total=5,
        completed=3,
        catalog_copies_done=1,
        playlist_writes_done=1,
        playlist_deletes_done=1,
        unlinks_done=1,
    )


def _summary() -> FullSyncTaskSummary:
    return FullSyncTaskSummary(
        actions_total=5,
        completed=5,
        failed=0,
        uncertain=0,
        complete=True,
        partial=False,
        duration_seconds=1.25,
        catalog_copies_done=1,
        playlist_writes_done=1,
        playlist_deletes_done=1,
        unlinks_done=1,
        deleted_tracks=1,
        preserved_tracks=2,
        plan_id="a" * 32,
        warnings=(FullSyncTaskWarning(code="unmanaged_orphan", severity="partial", message="preserved"),),
    )


def test_full_sync_payload_version_and_record_validation() -> None:
    assert TaskKind.FULL_SYNC.payload_version == FULL_SYNC_PAYLOAD_VERSION
    record = TaskRecord(
        task_id=TaskId("a" * 32),
        kind=TaskKind.FULL_SYNC,
        device_id=PC.device_id,
        state=TaskState.PENDING,
        version=1,
        created_at=NOW,
        updated_at=NOW,
        context=_context(),
        payload_version=FULL_SYNC_PAYLOAD_VERSION,
    )
    assert record.progress is None
    assert record.summary is None


def test_full_sync_context_roundtrip() -> None:
    context = _context()
    assert context_from_dict(context_to_dict(context), kind=TaskKind.FULL_SYNC) == context


def test_full_sync_progress_roundtrip_and_monotonic_merge() -> None:
    progress = _progress()
    restored = progress_from_dict(progress_to_dict(progress), kind=TaskKind.FULL_SYNC)
    assert restored == progress
    merged = progress.merged(FullSyncTaskProgress(actions_total=5, completed=4, playlist_writes_done=2))
    assert merged.completed == 4
    assert merged.catalog_copies_done == 1


def test_full_sync_summary_roundtrip() -> None:
    summary = _summary()
    assert summary_from_dict(summary_to_dict(summary), kind=TaskKind.FULL_SYNC) == summary


def test_partial_summary_cannot_be_complete() -> None:
    from syncope.application.errors import InvalidTaskDataError

    with pytest.raises(InvalidTaskDataError):
        FullSyncTaskSummary(
            actions_total=1,
            completed=1,
            failed=0,
            uncertain=0,
            complete=True,
            partial=True,
            duration_seconds=0.1,
        )


def test_planned_actions_are_phase_ordered_and_cover_deletion() -> None:
    deletion = make_deletion_plan(
        unlinks=(
            FullSyncUnlink(
                track_id=TrackId("track-1"), target=make_target("phone", "/storage/emulated/0/Music/A.flac")
            ),
        ),
        purges=(
            PlaylistGuard(
                original=make_target("phone", PHONE_PLAYLIST),
                output=b"#EXTM3U\n",
                removed_lines=(2,),
            ),
        ),
        delete_track_ids=(TrackId("track-1"),),
    )
    plan = make_full_sync_plan(
        catalog_plan=make_catalog_plan(make_copy_action(), plan_id="a" * 32),
        deletion_plan=deletion,
    )
    actions = planned_actions(plan)
    assert [action.phase for action in actions] == [
        FullSyncPhase.CATALOG_COPY,
        FullSyncPhase.OMNI_DELETE,
        FullSyncPhase.OMNI_DELETE,
        FullSyncPhase.DATABASE_CLEANUP,
        FullSyncPhase.DATABASE_CLEANUP,
        FullSyncPhase.DATABASE_CLEANUP,
    ]
    assert [action.kind for action in actions] == [
        FullSyncActionKind.CATALOG_COPY,
        FullSyncActionKind.PLAYLIST_PURGE,
        FullSyncActionKind.AUDIO_UNLINK,
        FullSyncActionKind.CATALOG_INGEST,
        FullSyncActionKind.CATALOG_DELETE,
        FullSyncActionKind.DATABASE_COMMIT,
    ]
