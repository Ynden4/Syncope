"""Plain CLI renderers keep progress paths labelled and unambiguous."""

from datetime import UTC, datetime

from factories.playlist_plans import make_pair, make_plan, make_write
from factories.tracks import make_track
from syncope.application.dto.serialization import track_to_dict
from syncope.application.dto.tasks import (
    CatalogTaskProgress,
    PlaylistSyncTaskContext,
    PlaylistSyncTaskSummary,
    TaskId,
    TaskKind,
    TaskProgress,
    TaskRecord,
    TaskState,
)
from syncope.application.playlists.sync.models import (
    PlaylistSyncObservation,
    PlaylistSyncStepRecord,
    PlaylistSyncStepState,
)
from syncope.domain.devices.models import DeviceId
from syncope.domain.tracks.models import TrackTags
from syncope.ui.cli.render import (
    format_catalog_progress,
    format_playlist_sync_apply,
    format_playlist_sync_plan,
    format_progress,
    format_track,
)


def test_catalog_progress_labels_the_current_path() -> None:
    line = format_catalog_progress("task-1", CatalogTaskProgress(scanned=1, path=r"C:\Music\song.mp3"))
    assert line == (
        "[task-1] scanned=1 eligible=0 processed=0 created=0 updated=0 skipped=0 "
        r"metadata_errors=0 hash_errors=0 path=C:\Music\song.mp3"
    )


def test_scan_progress_labels_path_or_root() -> None:
    assert format_progress("task-1", TaskProgress(path=r"C:\Music\song.mp3")).endswith(r"path=C:\Music\song.mp3")
    assert format_progress("task-1", TaskProgress(root=r"C:\Music")).endswith(r"root=C:\Music")
    assert format_progress("task-1", TaskProgress()) == "[task-1] directories=0 files=0 issues=0"


def raw_track():
    return make_track(
        tags=TrackTags(
            artist="Artist",
            title="Title",
            raw_tags=(("genre", ("Rock", "Pop")), ("comment", ("Hello",))),
        )
    )


def test_show_prints_raw_tags_compactly() -> None:
    rendered = format_track(raw_track())
    assert "raw_tags: genre=Rock | Pop; comment=Hello" in rendered


def test_track_json_includes_raw_tags() -> None:
    payload = track_to_dict(raw_track())
    assert payload["raw_tags"] == {"genre": ["Rock", "Pop"], "comment": ["Hello"]}


def test_playlist_apply_renderer_separates_merge_and_duplicate_removals() -> None:
    pair = make_pair(mode="master", leader_device_id=DeviceId("pc"))
    write = make_write(pair_id="pair-1", target=pair.left, output="#EXTM3U\nC:\\Music\\A.flac\n")
    plan = make_plan(pairs=(pair,), writes=(write,))
    now = datetime(2026, 1, 1, tzinfo=UTC)
    record = TaskRecord(
        task_id=TaskId("apply-task"),
        kind=TaskKind.PLAYLIST_SYNC_APPLY,
        device_id=DeviceId("pc"),
        state=TaskState.SUCCEEDED,
        version=1,
        created_at=now,
        updated_at=now,
        context=PlaylistSyncTaskContext(
            left_device_id=DeviceId("pc"),
            right_device_id=DeviceId("phone"),
            pair_id=None,
            plan_id=plan.plan_id,
            save=False,
        ),
        summary=PlaylistSyncTaskSummary(
            pairs_total=1,
            writes_total=1,
            writes_done=1,
            merge_removed=2,
            duplicates_reported=3,
            duplicates_removed=1,
            complete=True,
        ),
    )
    steps = (
        PlaylistSyncStepRecord(
            0,
            PlaylistSyncStepState.DONE,
            None,
            PlaylistSyncObservation.PUBLISHED,
            backup_sha256="a" * 64,
        ),
    )
    assert isinstance(record.summary, PlaylistSyncTaskSummary)
    rendered = format_playlist_sync_apply(record, plan, steps, record.summary)
    assert "merge_removed=2" in rendered
    assert "duplicates_reported=3" in rendered
    assert "duplicates_removed=1" in rendered
    assert "duplicates_removed=1" in rendered
    assert "backup=available" in rendered
    assert "rescan: playlists scan pc" in rendered


def test_playlist_plan_renderer_shows_modes_blockers_and_counters() -> None:
    pair = make_pair(mode="master", leader_device_id=DeviceId("pc"))
    write = make_write(pair_id="pair-1", target=pair.left, output="#EXTM3U\nC:\\Music\\A.flac\n")
    plan = make_plan(pairs=(pair,), writes=(write,))
    rendered = format_playlist_sync_plan(plan)
    assert "mode=master" in rendered
    assert "merge_removed=" in rendered
    assert "duplicates_removed=" in rendered
