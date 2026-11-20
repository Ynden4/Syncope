"""State machine, DTO invariants and versioned payload round-trips."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from factories.application import make_entry, make_record
from syncope.application.dto.serialization import (
    context_from_dict,
    context_to_dict,
    error_from_dict,
    error_to_dict,
    progress_from_dict,
    progress_to_dict,
    record_to_dict,
    summary_from_dict,
    summary_to_dict,
)
from syncope.application.dto.tasks import (
    TaskCursor,
    TaskError,
    TaskId,
    TaskKind,
    TaskProgress,
    TaskState,
    bounded_text,
    ensure_transition,
    escape_control,
)
from syncope.application.errors import InvalidCursorError, InvalidTaskDataError, InvalidTaskTransitionError


def test_allowed_and_forbidden_transitions() -> None:
    ensure_transition(TaskState.PENDING, TaskState.RUNNING)
    ensure_transition(TaskState.PENDING, TaskState.CANCELLED)
    ensure_transition(TaskState.RUNNING, TaskState.SUCCEEDED)
    ensure_transition(TaskState.PENDING, TaskState.INTERRUPTED)
    with pytest.raises(InvalidTaskTransitionError):
        ensure_transition(TaskState.PENDING, TaskState.SUCCEEDED)
    with pytest.raises(InvalidTaskTransitionError):
        ensure_transition(TaskState.SUCCEEDED, TaskState.RUNNING)
    with pytest.raises(InvalidTaskTransitionError):
        ensure_transition(TaskState.CANCELLED, TaskState.INTERRUPTED)


def test_terminal_states_are_immutable() -> None:
    entry = make_entry()
    record = make_record(entry, "t1")
    now = datetime.now(UTC)
    running = record.start(now)
    assert running.version == 2 and running.started_at == now
    failed = running.fail(now, TaskError(code="scan_failed", message="boom"))
    assert failed.version == 3 and failed.finished_at == now
    for terminal in (failed, running.succeed(now, _summary())):
        with pytest.raises(InvalidTaskTransitionError):
            terminal.cancel(now)
        with pytest.raises(InvalidTaskTransitionError):
            terminal.interrupt(now, TaskError(code="executor_lost", message="x"))


def _summary():
    from syncope.application.dto.tasks import TaskSummary

    return TaskSummary(directories=0, files=0, issues=0, complete=True, duration_seconds=0.0)


def test_completeness_is_unknown_before_a_result() -> None:
    record = make_record(make_entry(), "t2")
    assert record.complete is None
    running = record.start(datetime.now(UTC))
    assert running.complete is None


def test_progress_never_decreases() -> None:
    old = TaskProgress(directories=3, files=10, issues=1, path="a")
    new = TaskProgress(directories=1, files=12, issues=0, path="b")
    merged = old.merged(new)
    assert (merged.directories, merged.files, merged.issues) == (3, 12, 1)
    assert merged.path == "b"


def test_control_characters_are_escaped_and_text_bounded() -> None:
    assert escape_control("a\nb\x07") == "a\\nb\\x07"
    text = bounded_text("x" * 1000, 300)
    assert len(text) == 300


def test_invalid_ids_and_counters_rejected() -> None:
    with pytest.raises(InvalidTaskDataError):
        TaskId("  ")
    with pytest.raises(InvalidTaskDataError):
        TaskProgress(files=-1)
    with pytest.raises(InvalidTaskDataError):
        TaskProgress(files=True)


def test_payload_round_trip() -> None:
    record = make_record(make_entry(), "round-trip").start(datetime.now(UTC))
    context = context_from_dict(context_to_dict(record.context), kind=TaskKind.DEVICE_SCAN)
    assert context == record.context
    progress = TaskProgress(directories=1, files=2, issues=3, root="r", path="p")
    assert progress_from_dict(progress_to_dict(progress), kind=TaskKind.DEVICE_SCAN) == progress
    error = TaskError(code="scan_failed", message="broken")
    assert error_from_dict(error_to_dict(error)) == error
    summary = _summary()
    assert summary_from_dict(summary_to_dict(summary), kind=TaskKind.DEVICE_SCAN) == summary
    payload = record_to_dict(record)
    assert payload["state"] == "running" and payload["complete"] is None
    assert "token" not in str(payload)


def test_unknown_payload_version_rejected() -> None:
    with pytest.raises(InvalidTaskDataError):
        progress_from_dict({"v": 999}, kind=TaskKind.DEVICE_SCAN)


def test_cursor_round_trip_and_rejection() -> None:
    cursor = TaskCursor(created_at=datetime.now(UTC), task_id=TaskId("abc"))
    assert TaskCursor.decode(cursor.encode()) == cursor
    with pytest.raises(InvalidCursorError):
        TaskCursor.decode("not-a-cursor")
