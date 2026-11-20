"""Playlist task DTOs and kind-aware codecs."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from syncope.application.dto.devices import ScanOptions
from syncope.application.dto.playlists import PlaylistDiagnostic, PlaylistScanOutcome
from syncope.application.dto.serialization import (
    context_from_dict,
    context_to_dict,
    progress_from_dict,
    progress_to_dict,
    record_to_dict,
    summary_from_dict,
    summary_to_dict,
)
from syncope.application.dto.tasks import (
    PLAYLIST_PAYLOAD_VERSION,
    PlaylistTaskContext,
    PlaylistTaskDiagnostic,
    PlaylistTaskProgress,
    PlaylistTaskSummary,
    TaskContext,
    TaskId,
    TaskKind,
    TaskRecord,
    TaskState,
)
from syncope.application.errors import InvalidTaskDataError
from syncope.application.tasks.diagnostics import build_playlist_summary
from syncope.domain.devices.models import DeviceId, DeviceKind
from syncope.domain.playlists.models import PlaylistDiagnosticKind

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def context() -> PlaylistTaskContext:
    return PlaylistTaskContext(
        device_id=DeviceId("pc"),
        device_name="pc",
        device_kind=DeviceKind.WINDOWS,
        roots=(("music", r"C:\Music"),),
        excluded=(),
        extensions=("m3u8",),
        max_file_bytes=4194304,
        max_entries=50000,
        fingerprint="f",
    )


def test_playlist_payload_round_trip() -> None:
    assert TaskKind.PLAYLIST_SCAN.payload_version == PLAYLIST_PAYLOAD_VERSION
    assert context_from_dict(context_to_dict(context()), kind=TaskKind.PLAYLIST_SCAN) == context()
    progress = PlaylistTaskProgress(scanned=3, candidates=2, processed=1, created=1, path="p")
    assert progress_from_dict(progress_to_dict(progress), kind=TaskKind.PLAYLIST_SCAN) == progress
    summary = PlaylistTaskSummary(
        scanned=3,
        candidates=2,
        processed=1,
        created=1,
        updated=0,
        skipped=0,
        entries_resolved=2,
        entries_skipped=0,
        enumeration_complete=True,
        complete=True,
        duration_seconds=0.5,
        diagnostics=(PlaylistTaskDiagnostic(code="track_not_found", path="p", message="m", line=2),),
    )
    restored = summary_from_dict(summary_to_dict(summary), kind=TaskKind.PLAYLIST_SCAN)
    assert restored == summary
    payload = record_to_dict(
        TaskRecord(
            task_id=TaskId("playlist"),
            kind=TaskKind.PLAYLIST_SCAN,
            device_id=DeviceId("pc"),
            state=TaskState.SUCCEEDED,
            version=3,
            created_at=NOW,
            updated_at=NOW,
            context=context(),
            progress=progress,
            summary=summary,
            payload_version=PLAYLIST_PAYLOAD_VERSION,
        )
    )
    assert payload["kind"] == "playlist_scan"
    assert payload["context"]["v"] == 1
    assert payload["summary"]["diagnostics"][0]["line"] == 2


def test_playlist_payload_is_not_decoded_as_device_v1() -> None:
    with pytest.raises(InvalidTaskDataError):
        context_from_dict(context_to_dict(context()), kind=TaskKind.DEVICE_SCAN)
    with pytest.raises(InvalidTaskDataError):
        progress_from_dict(progress_to_dict(PlaylistTaskProgress()), kind=TaskKind.DEVICE_SCAN)
    with pytest.raises(InvalidTaskDataError):
        summary_from_dict(
            summary_to_dict(
                PlaylistTaskSummary(
                    scanned=0,
                    candidates=0,
                    processed=0,
                    created=0,
                    updated=0,
                    skipped=0,
                    entries_resolved=0,
                    entries_skipped=0,
                    enumeration_complete=True,
                    complete=True,
                    duration_seconds=0.0,
                )
            ),
            kind=TaskKind.DEVICE_SCAN,
        )


def test_record_rejects_mismatched_context() -> None:
    with pytest.raises(InvalidTaskDataError):
        TaskRecord(
            task_id=TaskId("playlist"),
            kind=TaskKind.PLAYLIST_SCAN,
            device_id=DeviceId("pc"),
            state=TaskState.PENDING,
            version=1,
            created_at=NOW,
            updated_at=NOW,
            context=TaskContext(
                device_id=DeviceId("pc"),
                device_name="pc",
                device_kind=DeviceKind.WINDOWS,
                roots=(("music", r"C:\Music"),),
                excluded=(),
                options=ScanOptions(workers=1, progress_interval=1.0),
                fingerprint="f",
            ),
            payload_version=PLAYLIST_PAYLOAD_VERSION,
        )


def test_build_playlist_summary_bounds_diagnostics() -> None:
    diagnostics = tuple(
        PlaylistDiagnostic(code=PlaylistDiagnosticKind.INVALID_PATH, path=f"p{index}", message="m")
        for index in range(105)
    )
    outcome = PlaylistScanOutcome(
        scanned=1,
        candidates=1,
        processed=1,
        created=0,
        updated=0,
        skipped=1,
        entries_resolved=0,
        entries_skipped=1,
        enumeration_complete=True,
        diagnostics=diagnostics,
        dropped_diagnostics=0,
    )
    summary = build_playlist_summary(outcome, 1.0)
    assert len(summary.diagnostics) == 100
    assert summary.dropped_diagnostics == 5
    assert summary.complete is False
