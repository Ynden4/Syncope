"""Progress callbacks and bounded persistence live in the extracted reporter."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from factories.application import make_entry, make_record
from syncope.application.dto.tasks import PlaylistSyncTaskProgress, SyncTaskProgress, TaskState
from syncope.application.tasks.execution import TaskExecution
from syncope.application.tasks.progress import ProgressReporter


class RecordingWriter:
    def __init__(self) -> None:
        self.operations: list[Callable[[Any], Awaitable[Any]]] = []

    async def write(self, execution: TaskExecution, operation: Callable[[Any], Awaitable[Any]]) -> Any:
        del execution
        self.operations.append(operation)
        return True


def _execution() -> TaskExecution:
    record = make_record(make_entry(), "task-1")
    return TaskExecution(
        record=record,
        done=asyncio.get_running_loop().create_future(),
        latest=SyncTaskProgress(),
    )


async def test_sync_progress_merges_monotonically_and_wakes_both_pumps() -> None:
    reporter = ProgressReporter(
        RecordingWriter(),
        clock=lambda: None,
        monotonic=lambda: 0.0,
        interval=1.0,
    )
    execution = _execution()
    callback = reporter.sync_callback(execution)
    callback(SyncTaskProgress(actions_total=2, completed=1))
    callback(SyncTaskProgress(actions_total=2, completed=0, failed=1))
    assert execution.latest == SyncTaskProgress(actions_total=2, completed=1, failed=1)
    assert execution.journal_wakeup.is_set()
    assert execution.presenter_wakeup.is_set()


async def test_playlist_sync_progress_keeps_the_latest_committed_checkpoint() -> None:
    reporter = ProgressReporter(
        RecordingWriter(),
        clock=lambda: None,
        monotonic=lambda: 0.0,
        interval=1.0,
    )
    execution = _execution()
    execution.latest = PlaylistSyncTaskProgress(pairs_total=2, pairs_done=1)
    reporter.playlist_sync_callback(execution)(
        PlaylistSyncTaskProgress(pairs_total=2, pairs_done=1, writes_total=2, writes_done=1)
    )
    assert isinstance(execution.latest, PlaylistSyncTaskProgress)
    assert execution.latest.writes_done == 1


async def test_write_progress_uses_the_running_record() -> None:
    writer = RecordingWriter()
    reporter = ProgressReporter(
        writer,
        clock=lambda: None,
        monotonic=lambda: 0.0,
        interval=1.0,
    )
    execution = _execution()
    execution.record = execution.record.start(execution.record.created_at)
    assert execution.record.state is TaskState.RUNNING
    execution.latest = SyncTaskProgress(actions_total=3)
    await reporter.write_progress(execution)
    assert len(writer.operations) == 1
