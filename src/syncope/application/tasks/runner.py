"""Worker that executes one task kind and maps failures to structured errors."""

from __future__ import annotations

import asyncio
import logging

from syncope.application.catalog.ports import CatalogExecutorProtocol
from syncope.application.catalog_sync.ports import SyncTaskExecutorProtocol
from syncope.application.devices.ports import DeviceTransportProviderProtocol, TransportLeaseProtocol
from syncope.application.dto.tasks import (
    FullSyncTaskContext,
    SyncTaskContext,
    TaskError,
    TaskKind,
    bounded_text,
)
from syncope.application.errors import ExecutorStateError
from syncope.application.full_sync.ports import FullSyncTaskExecutorProtocol
from syncope.application.matching.ports import MatchingExecutorProtocol
from syncope.application.playlists.ports import PlaylistExecutorProtocol
from syncope.application.playlists.sync.ports import (
    PlaylistSyncTaskExecutorProtocol,
)
from syncope.application.tasks.diagnostics import (
    catalog_error,
    journal_error,
    matching_error,
    playlist_error,
    scan_error,
    sync_error,
    transport_error,
)
from syncope.application.tasks.errors import TransportAcquisitionError
from syncope.application.tasks.execution import TaskExecution, TaskResult
from syncope.application.tasks.lifecycle import TaskLifecycle
from syncope.application.tasks.progress import ProgressReporter

logger = logging.getLogger(__name__)


class TaskRunner:
    """Run one submitted task through the configured executors."""

    def __init__(
        self,
        *,
        limiter: asyncio.Semaphore | None,
        transports: DeviceTransportProviderProtocol,
        catalog: CatalogExecutorProtocol | None,
        playlists: PlaylistExecutorProtocol | None,
        matching: MatchingExecutorProtocol | None,
        sync: SyncTaskExecutorProtocol | None,
        playlist_sync: PlaylistSyncTaskExecutorProtocol | None,
        full_sync: FullSyncTaskExecutorProtocol | None,
        progress: ProgressReporter,
        lifecycle: TaskLifecycle,
    ) -> None:
        self._limiter = limiter
        self._transports = transports
        self._catalog = catalog
        self._playlists = playlists
        self._matching = matching
        self._sync = sync
        self._playlist_sync = playlist_sync
        self._full_sync = full_sync
        self._progress = progress
        self._lifecycle = lifecycle

    async def run(self, execution: TaskExecution) -> None:
        result: TaskResult = None
        failure: TaskError | None = None
        succeeded = False
        started = False
        cancelled = False
        catalog_task = execution.record.kind is TaskKind.CATALOG_SCAN
        playlist_task = execution.record.kind is TaskKind.PLAYLIST_SCAN
        matching_task = execution.record.kind is TaskKind.MATCHING
        sync_plan_task = execution.record.kind is TaskKind.CATALOG_SYNC_PLAN
        sync_apply_task = execution.record.kind is TaskKind.CATALOG_SYNC_APPLY
        playlist_discover_task = execution.record.kind is TaskKind.PLAYLIST_DISCOVER
        playlist_plan_task = execution.record.kind is TaskKind.PLAYLIST_SYNC_PLAN
        playlist_apply_task = execution.record.kind is TaskKind.PLAYLIST_SYNC_APPLY
        full_sync_task = execution.record.kind is TaskKind.FULL_SYNC
        managed_task = catalog_task or playlist_task
        try:
            if self._limiter is not None:
                await self._limiter.acquire()
            try:
                await self._lifecycle.mark_running(execution)
                started = True
                journal_pump = None if managed_task else asyncio.create_task(self._progress.journal_pump(execution))
                presenter_pump = (
                    asyncio.create_task(self._progress.presenter_pump(execution))
                    if execution.presenter is not None
                    else None
                )
                try:
                    if full_sync_task:
                        if self._full_sync is None:
                            raise ExecutorStateError("full sync is unavailable in this runtime")
                        context = execution.record.context
                        if not isinstance(context, FullSyncTaskContext):
                            raise ExecutorStateError("full sync requires a full-sync context")
                        full_sync_outcome = await self._full_sync.execute(
                            execution.record.task_id,
                            context,
                            on_progress=self._progress.full_sync_callback(execution),
                            is_stopping=lambda: execution.finalizing,
                        )
                        result = full_sync_outcome
                        if full_sync_outcome.error is not None:
                            failure = full_sync_outcome.error
                        else:
                            succeeded = True
                        execution.finalizing = True
                    elif playlist_discover_task:
                        if self._playlist_sync is None or execution.playlist_sync_entries is None:
                            raise ExecutorStateError("playlist discovery is unavailable in this runtime")
                        left_entry, right_entry = execution.playlist_sync_entries
                        result = await self._playlist_sync.discover(
                            left_entry,
                            right_entry,
                            save=execution.playlist_save,
                            accept_unverified=execution.playlist_accept_unverified,
                            on_progress=self._progress.playlist_sync_callback(execution),
                            is_stopping=lambda: execution.finalizing,
                        )
                        succeeded = True
                        execution.finalizing = True
                    elif playlist_plan_task:
                        if self._playlist_sync is None or execution.playlist_preparation is None:
                            raise ExecutorStateError("playlist sync planning is unavailable in this runtime")
                        result = await self._playlist_sync.plan(
                            execution.playlist_preparation,
                            on_progress=self._progress.playlist_sync_callback(execution),
                            is_stopping=lambda: execution.finalizing,
                        )
                        succeeded = True
                        execution.finalizing = True
                    elif playlist_apply_task:
                        if (
                            self._playlist_sync is None
                            or execution.playlist_sync_entries is None
                            or execution.playlist_plan_id is None
                        ):
                            raise ExecutorStateError("playlist sync apply is unavailable in this runtime")
                        left_entry, right_entry = execution.playlist_sync_entries
                        playlist_apply_outcome = await self._playlist_sync.apply(
                            execution.playlist_plan_id,
                            execution.record.task_id,
                            left_entry,
                            right_entry,
                            on_progress=self._progress.playlist_sync_callback(execution),
                            is_stopping=lambda: execution.finalizing,
                        )
                        result = playlist_apply_outcome
                        if playlist_apply_outcome.report.failed or playlist_apply_outcome.report.uncertain:
                            failure = TaskError(
                                code="playlist_publish_uncertain"
                                if playlist_apply_outcome.report.uncertain
                                else "playlist_publish_failed",
                                message=bounded_text(
                                    "one or more playlist writes failed; a new plan is required",
                                    500,
                                ),
                            )
                        else:
                            succeeded = True
                        execution.finalizing = True
                    elif sync_plan_task:
                        if self._sync is None or execution.sync_entries is None:
                            raise ExecutorStateError("sync planning is unavailable in this runtime")
                        left_entry, right_entry = execution.sync_entries
                        context = execution.record.context
                        if not isinstance(context, SyncTaskContext):
                            raise ExecutorStateError("sync planning requires a sync context")
                        result = await self._sync.plan(
                            context,
                            left_entry,
                            right_entry,
                            on_progress=self._progress.sync_callback(execution),
                            is_stopping=lambda: execution.finalizing,
                        )
                        succeeded = True
                        execution.finalizing = True
                    elif sync_apply_task:
                        if self._sync is None or execution.sync is None:
                            raise ExecutorStateError("sync apply is unavailable in this runtime")
                        apply_outcome = await self._sync.apply(
                            execution.sync,
                            task_id=execution.record.task_id,
                            on_progress=self._progress.sync_callback(execution),
                            is_stopping=lambda: execution.finalizing,
                        )
                        result = apply_outcome
                        if apply_outcome.error is not None:
                            failure = apply_outcome.error
                        else:
                            succeeded = True
                        execution.finalizing = True
                    elif matching_task:
                        if self._matching is None or execution.matching is None:
                            raise ExecutorStateError("matching is unavailable in this runtime")
                        result = await self._matching.execute(
                            execution.matching,
                            task_id=execution.record.task_id,
                            on_progress=self._progress.matching_callback(execution),
                            is_stopping=lambda: execution.finalizing,
                        )
                        succeeded = True
                        execution.finalizing = True
                    else:
                        entry = execution.entry
                        if entry is None:
                            raise ExecutorStateError("device tasks require a registry entry")
                        lease: TransportLeaseProtocol
                        try:
                            lease = await self._transports.acquire(entry)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            raise TransportAcquisitionError(exc) from exc
                        try:
                            if catalog_task:
                                if self._catalog is None:
                                    raise ExecutorStateError("catalog scans are unavailable in this runtime")
                                result = await self._catalog.execute(
                                    entry,
                                    lease.device,
                                    task_id=execution.record.task_id,
                                    on_progress=self._progress.catalog_callback(execution),
                                    is_stopping=lambda: execution.finalizing,
                                )
                            elif playlist_task:
                                if self._playlists is None:
                                    raise ExecutorStateError("playlist scans are unavailable in this runtime")
                                result = await self._playlists.execute(
                                    entry,
                                    lease.device,
                                    task_id=execution.record.task_id,
                                    on_progress=self._progress.playlist_callback(execution),
                                    is_stopping=lambda: execution.finalizing,
                                )
                            else:
                                result = await lease.device.full_scan(
                                    on_progress=self._progress.scan_callback(execution)
                                )
                            succeeded = True
                            # No await between the transport return and this flag:
                            # a later cancellation request cannot undo the result.
                            execution.finalizing = True
                        finally:
                            try:
                                await self._lifecycle.protected(lease.aclose())
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                logger.exception("cannot close the transport for %s", execution.record.task_id.value)
                finally:
                    execution.finalizing = True
                    if journal_pump is not None:
                        execution.journal_wakeup.set()
                    # Drain a short database write instead of cancelling its
                    # driver call, which can strand a SQLite write transaction.
                    if presenter_pump is not None:
                        presenter_pump.cancel()
                    pumps = [pump for pump in (journal_pump, presenter_pump) if pump is not None]
                    if pumps:
                        await asyncio.gather(*pumps, return_exceptions=True)
            finally:
                if self._limiter is not None:
                    self._limiter.release()
        except asyncio.CancelledError:
            cancelled = True
            if execution.journal_failure is not None:
                failure = journal_error(execution.journal_failure)
        except TransportAcquisitionError as exc:
            failure = transport_error(exc.original)
        except Exception as exc:
            if catalog_task:
                failure = catalog_error(exc)
            elif playlist_task:
                failure = playlist_error(exc)
            elif matching_task:
                failure = matching_error(exc)
            elif playlist_discover_task or playlist_plan_task or playlist_apply_task:
                failure = TaskError(code="playlist_plan_invalid", message=bounded_text(str(exc), 500))
            elif full_sync_task:
                failure = TaskError(
                    code="full_sync_failed",
                    message=bounded_text(str(exc) or type(exc).__name__, 500),
                )
            elif sync_plan_task or sync_apply_task:
                failure = sync_error(exc)
            else:
                failure = scan_error(exc)
        execution.finalizing = True
        if execution.journal_failure is not None:
            succeeded = False
            failure = journal_error(execution.journal_failure)
        await self._lifecycle.finish(
            execution,
            succeeded=succeeded,
            started=started,
            cancelled=cancelled,
            result=result,
            failure=failure,
        )


__all__ = ["TaskRunner"]
