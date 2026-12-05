"""Progress callbacks and the two bounded background pumps."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, cast

from syncope.application.dto.tasks import (
    CatalogTaskProgress,
    FullSyncTaskProgress,
    MatchingTaskProgress,
    PlaylistSyncTaskProgress,
    PlaylistTaskProgress,
    SyncTaskProgress,
    TaskProgress,
    TaskState,
    bounded_text,
)
from syncope.application.errors import TaskJournalError
from syncope.application.tasks.execution import TaskExecution
from syncope.application.tasks.ports import TaskJournalProtocol
from syncope.domain.devices.scan import ScanProgress

logger = logging.getLogger(__name__)

type WriteOperation = Callable[[TaskJournalProtocol], Awaitable[Any]]


class ProgressWriter(Protocol):
    """The narrow part of the lifecycle needed by progress persistence."""

    async def write(self, execution: TaskExecution, operation: WriteOperation) -> Any: ...


class ProgressReporter:
    """Map transport/service callbacks into latest progress and wake pumps."""

    def __init__(
        self,
        journal: ProgressWriter,
        *,
        clock: Callable[[], Any],
        monotonic: Callable[[], float],
        interval: float,
    ) -> None:
        self._journal = journal
        self._clock = clock
        self._monotonic = monotonic
        self._interval = interval

    def scan_callback(self, execution: TaskExecution) -> Callable[[ScanProgress], Awaitable[None]]:
        async def on_progress(progress: ScanProgress) -> None:
            # No awaits: a slow presenter or database never blocks the transport.
            mapped = TaskProgress(
                directories=progress.directories,
                files=progress.files,
                issues=progress.issues,
                root=None if progress.root is None else bounded_text(progress.root, 500),
                path=None if progress.path is None else bounded_text(progress.path, 500),
            )
            current = execution.latest
            execution.latest = current.merged(mapped) if isinstance(current, TaskProgress) else mapped
            execution.journal_wakeup.set()
            execution.presenter_wakeup.set()

        return on_progress

    def catalog_callback(self, execution: TaskExecution) -> Callable[[CatalogTaskProgress], None]:
        def on_progress(progress: CatalogTaskProgress) -> None:
            # The catalog service commits counters and tracks atomically before
            # publishing them; the presenter is woken without awaiting.
            current = execution.latest
            execution.latest = current.merged(progress) if isinstance(current, CatalogTaskProgress) else progress
            execution.presenter_wakeup.set()

        return on_progress

    def playlist_callback(self, execution: TaskExecution) -> Callable[[PlaylistTaskProgress], None]:
        def on_progress(progress: PlaylistTaskProgress) -> None:
            # The playlist service commits counters and entries atomically before
            # publishing them; the presenter is woken without awaiting.
            execution.latest = progress
            execution.presenter_wakeup.set()

        return on_progress

    def matching_callback(self, execution: TaskExecution) -> Callable[[MatchingTaskProgress], None]:
        def on_progress(progress: MatchingTaskProgress) -> None:
            # Matching is read-only; the journal pump persists the latest counters.
            current = execution.latest
            execution.latest = current.merged(progress) if isinstance(current, MatchingTaskProgress) else progress
            execution.journal_wakeup.set()
            execution.presenter_wakeup.set()

        return on_progress

    def playlist_sync_callback(self, execution: TaskExecution) -> Callable[[PlaylistSyncTaskProgress], None]:
        def on_progress(progress: PlaylistSyncTaskProgress) -> None:
            current = execution.latest
            execution.latest = current.merged(progress) if isinstance(current, PlaylistSyncTaskProgress) else progress
            execution.journal_wakeup.set()
            execution.presenter_wakeup.set()

        return on_progress

    def full_sync_callback(self, execution: TaskExecution) -> Callable[[FullSyncTaskProgress], None]:
        def on_progress(progress: FullSyncTaskProgress) -> None:
            current = execution.latest
            execution.latest = current.merged(progress) if isinstance(current, FullSyncTaskProgress) else progress
            execution.journal_wakeup.set()
            execution.presenter_wakeup.set()

        return on_progress

    def sync_callback(self, execution: TaskExecution) -> Callable[[SyncTaskProgress], None]:
        def on_progress(progress: SyncTaskProgress) -> None:
            current = execution.latest
            execution.latest = current.merged(progress) if isinstance(current, SyncTaskProgress) else progress
            execution.journal_wakeup.set()
            execution.presenter_wakeup.set()

        return on_progress

    async def journal_pump(self, execution: TaskExecution) -> None:
        last_write = self._monotonic() - self._interval
        while True:
            await execution.journal_wakeup.wait()
            execution.journal_wakeup.clear()
            if execution.stopping():
                return
            if execution.record.state is not TaskState.RUNNING:
                continue
            delay = self._interval - (self._monotonic() - last_write)
            if delay > 0:
                await asyncio.sleep(delay)
            if execution.finalizing:
                return
            await self.write_progress(execution)
            last_write = self._monotonic()

    async def write_progress(self, execution: TaskExecution) -> None:
        now = self._clock()
        progress = execution.latest
        try:
            await self._journal.write(
                execution,
                lambda journal: journal.write_progress(execution.record.task_id, progress, now),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            execution.journal_failure = TaskJournalError(f"cannot persist scan progress ({type(exc).__name__})")
            if execution.task is not None and not execution.finalizing:
                execution.task.cancel()

    async def presenter_pump(self, execution: TaskExecution) -> None:
        presenter = execution.presenter
        if presenter is None:
            return
        while True:
            await execution.presenter_wakeup.wait()
            execution.presenter_wakeup.clear()
            try:
                await presenter(cast(Any, execution.latest))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("progress presenter failed; disabling it for %s", execution.record.task_id.value)
                return


__all__ = ["ProgressReporter", "ProgressWriter", "WriteOperation"]
