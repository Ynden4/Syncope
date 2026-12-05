"""Foreground-friendly task manager facade: submit, progress, cancellation, recovery (ADR-0026).

The manager owns asyncio workers but no global single-task variable and no OS
lock: ownership is acquired by the composition root and execution limits are
replaceable. Terminal state is decided by the application after the transport
returns or raises, never by a terminal `ScanProgress` callback.

Submission, progress persistence, worker execution, terminal transitions and
kind-specific result handling live in narrow collaborators; this module keeps
the public application service surface stable.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from syncope.application.catalog.ports import CatalogExecutorProtocol
from syncope.application.catalog_sync.ports import SyncTaskExecutorProtocol
from syncope.application.devices.ports import (
    DeviceRegistryProtocol,
    DeviceTransportProviderProtocol,
)
from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.tasks import (
    TaskCursor,
    TaskEvent,
    TaskEventDraft,
    TaskEventType,
    TaskId,
    TaskPage,
    TaskRecord,
    TaskState,
)
from syncope.application.errors import ExecutorStateError, TaskJournalError
from syncope.application.full_sync.ports import FullSyncTaskExecutorProtocol
from syncope.application.matching.ports import MatchingExecutorProtocol
from syncope.application.playlists.ports import PlaylistExecutorProtocol
from syncope.application.playlists.sync.models import (
    PlaylistSyncStepRecord,
    StoredPlaylistSyncPlan,
)
from syncope.application.playlists.sync.ports import (
    PlaylistSyncInspectOutcome,
    PlaylistSyncTaskExecutorProtocol,
)
from syncope.application.tasks.execution import (
    PlaylistSyncPresenter,
    ProgressPresenter,
    TaskOutcome,
)
from syncope.application.tasks.lifecycle import TaskLifecycle
from syncope.application.tasks.ports import Clock, TaskIdFactory, TaskUnitOfWorkFactory
from syncope.application.tasks.progress import ProgressReporter
from syncope.application.tasks.runner import TaskRunner
from syncope.application.tasks.submission import TaskSubmissionService
from syncope.domain.devices.models import DeviceId

logger = logging.getLogger(__name__)


class TaskManager:
    """Application service for device scans and the durable task journal."""

    def __init__(
        self,
        uow_factory: TaskUnitOfWorkFactory,
        registry: DeviceRegistryProtocol,
        transports: DeviceTransportProviderProtocol,
        *,
        catalog: CatalogExecutorProtocol | None = None,
        playlists: PlaylistExecutorProtocol | None = None,
        matching: MatchingExecutorProtocol | None = None,
        sync: SyncTaskExecutorProtocol | None = None,
        playlist_sync: PlaylistSyncTaskExecutorProtocol | None = None,
        full_sync: FullSyncTaskExecutorProtocol | None = None,
        clock: Clock = lambda: datetime.now(UTC),
        id_factory: TaskIdFactory | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        progress_interval: float = 1.0,
        cleanup_timeout: float = 10.0,
        max_concurrent: int | None = None,
    ) -> None:
        if progress_interval <= 0:
            raise ValueError("progress_interval must be positive")
        if cleanup_timeout <= 0:
            raise ValueError("cleanup_timeout must be positive")
        if max_concurrent is not None and (type(max_concurrent) is not int or max_concurrent <= 0):
            raise ValueError("max_concurrent must be a positive integer")
        self._uow_factory = uow_factory
        self._registry = registry
        self._transports = transports
        self._clock = clock
        self._id_factory = id_factory or (lambda: TaskId(uuid.uuid4().hex))
        limiter = asyncio.Semaphore(max_concurrent) if max_concurrent is not None else None
        self._lifecycle = TaskLifecycle(
            uow_factory,
            clock=clock,
            cleanup_timeout=cleanup_timeout,
            release=lambda task_id: self._submissions.release(task_id),
        )
        progress = ProgressReporter(
            self._lifecycle,
            clock=clock,
            monotonic=monotonic,
            interval=progress_interval,
        )
        self._runner = TaskRunner(
            limiter=limiter,
            transports=transports,
            catalog=catalog,
            playlists=playlists,
            matching=matching,
            sync=sync,
            playlist_sync=playlist_sync,
            full_sync=full_sync,
            progress=progress,
            lifecycle=self._lifecycle,
        )
        self._submissions = TaskSubmissionService(
            uow_factory=uow_factory,
            registry=registry,
            transports=transports,
            runner=self._runner,
            clock=clock,
            id_factory=self._id_factory,
            catalog=catalog,
            playlists=playlists,
            matching=matching,
            sync=sync,
            playlist_sync=playlist_sync,
        )

    # ------------------------------------------------------------------ reads

    async def recover(self) -> tuple[TaskRecord, ...]:
        """Interrupt leftover unfinished tasks once, after ownership was acquired."""
        return await self._lifecycle.recover()

    async def get(self, task_id: TaskId) -> TaskRecord:
        """Current durable state; works for tasks owned by other processes too."""
        async with self._uow_factory() as uow:
            return await uow.tasks.get(task_id)

    async def list_tasks(
        self,
        *,
        state: TaskState | None = None,
        limit: int = 50,
        cursor: TaskCursor | None = None,
        device_id: DeviceId | None = None,
    ) -> TaskPage:
        """Newest-first history with deterministic pagination."""
        async with self._uow_factory() as uow:
            return await uow.tasks.list_page(state=state, limit=limit, cursor=cursor, device_id=device_id)

    async def journal(self, task_id: TaskId, *, limit: int = 100, after_sequence: int = 0) -> tuple[TaskEvent, ...]:
        """Ordered durable events of one task."""
        async with self._uow_factory() as uow:
            return await uow.tasks.list_events(task_id, limit=limit, after_sequence=after_sequence)

    async def latest_scan(self, device_id: DeviceId) -> TaskRecord | None:
        """Newest recorded scan of a device, even if it was removed from YAML."""
        async with self._uow_factory() as uow:
            return await uow.tasks.latest_for_device(device_id)

    async def get_playlist_plan(self, plan_id: str) -> StoredPlaylistSyncPlan | None:
        """Read one sealed playlist plan without claiming or mutating it."""
        async with self._uow_factory() as uow:
            return await uow.playlist_sync.get(plan_id)

    async def playlist_steps(self, plan_id: str) -> tuple[PlaylistSyncStepRecord, ...]:
        """Read the durable ledger steps of one playlist plan."""
        async with self._uow_factory() as uow:
            return await uow.playlist_sync.list_steps(plan_id)

    # ----------------------------------------------------------------- submit

    def validate_scan(self, device_id: DeviceId) -> DeviceEntry:
        """Reject invalid requests before any task is created."""
        return self._submissions.validate_scan(device_id)

    async def submit_scan(
        self,
        device_id: DeviceId,
        *,
        on_progress: ProgressPresenter | None = None,
    ) -> TaskRecord:
        """Submit a foreground device scan."""
        return await self._submissions.submit_scan(device_id, on_progress=on_progress)

    async def submit_catalog_scan(
        self,
        device_id: DeviceId,
        *,
        on_progress: ProgressPresenter | None = None,
    ) -> TaskRecord:
        """Submit a music catalog scan for any enabled device."""
        return await self._submissions.submit_catalog_scan(device_id, on_progress=on_progress)

    async def submit_playlist_scan(
        self,
        device_id: DeviceId,
        *,
        on_progress: ProgressPresenter | None = None,
    ) -> TaskRecord:
        """Submit a playlist import for any enabled device."""
        return await self._submissions.submit_playlist_scan(device_id, on_progress=on_progress)

    async def submit_matching(
        self,
        local_device_id: DeviceId,
        remote_device_id: DeviceId,
        *,
        pair_id: str | None = None,
        on_progress: ProgressPresenter | None = None,
    ) -> TaskRecord:
        """Submit a durable matching run without acquiring any transport."""
        return await self._submissions.submit_matching(
            local_device_id,
            remote_device_id,
            pair_id=pair_id,
            on_progress=on_progress,
        )

    async def submit_sync_plan(
        self,
        left: DeviceId,
        right: DeviceId,
        *,
        slot: str | None = None,
        pair_id: str | None = None,
        include_deletes: bool = False,
        on_progress: ProgressPresenter | None = None,
    ) -> TaskRecord:
        """Submit a durable sync planning run."""
        return await self._submissions.submit_sync_plan(
            left,
            right,
            slot=slot,
            pair_id=pair_id,
            include_deletes=include_deletes,
            on_progress=on_progress,
        )

    async def submit_sync_apply(
        self,
        plan_id: str,
        *,
        confirm_deletes: bool = False,
        on_progress: ProgressPresenter | None = None,
    ) -> TaskRecord:
        """Claim a sealed plan and create one pending apply task atomically."""
        return await self._submissions.submit_sync_apply(
            plan_id, confirm_deletes=confirm_deletes, on_progress=on_progress
        )

    async def preplan_full_sync(
        self,
        plan_id: str,
        left: DeviceId,
        right: DeviceId,
        build: Callable[[DeviceEntry, DeviceEntry], Awaitable[object]],
    ) -> object:
        """Reserve both devices and build a sealed full-sync plan without a task."""
        from syncope.application.full_sync.models import FullSyncPlan

        plan = await self._submissions.preplan_full_sync(
            plan_id,
            left,
            right,
            lambda left_entry, right_entry: cast(
                Awaitable[FullSyncPlan],
                build(left_entry, right_entry),
            ),
        )
        return plan

    def release_full_sync_preplan(self, plan_id: str) -> None:
        """Release the reservation of an unconfirmed preplan."""
        self._release(TaskId(plan_id))

    async def submit_full_sync(
        self,
        plan: object,
        left: DeviceId,
        right: DeviceId,
        *,
        on_progress: ProgressPresenter | None = None,
    ) -> TaskRecord:
        """Persist a preplanned full sync and start its worker."""
        from syncope.application.full_sync.models import FullSyncPlan

        if not isinstance(plan, FullSyncPlan):
            raise ExecutorStateError("full sync submission requires a sealed plan")
        return await self._submissions.submit_full_sync(
            plan,
            left,
            right,
            on_progress=on_progress,
        )

    async def submit_playlist_discover(
        self,
        left: DeviceId,
        right: DeviceId,
        *,
        save: bool,
        accept_unverified: bool = False,
        on_progress: PlaylistSyncPresenter | None = None,
    ) -> TaskRecord:
        """Submit one durable automatic playlist discovery run."""
        return await self._submissions.submit_playlist_discover(
            left,
            right,
            save=save,
            accept_unverified=accept_unverified,
            on_progress=on_progress,
        )

    async def submit_playlist_sync_plan(
        self,
        left: DeviceId,
        right: DeviceId,
        *,
        pair_id: str | None = None,
        on_progress: PlaylistSyncPresenter | None = None,
    ) -> TaskRecord:
        """Submit a durable playlist sync planning run."""
        return await self._submissions.submit_playlist_sync_plan(
            left,
            right,
            pair_id=pair_id,
            on_progress=on_progress,
        )

    async def submit_playlist_sync_apply(
        self,
        plan_id: str,
        *,
        on_progress: PlaylistSyncPresenter | None = None,
    ) -> TaskRecord:
        """Claim a sealed playlist plan and create one pending apply task."""
        return await self._submissions.submit_playlist_sync_apply(plan_id, on_progress=on_progress)

    async def inspect_playlist_sync(
        self,
        plan_id: str,
        *,
        backup_dir: Path | None = None,
    ) -> PlaylistSyncInspectOutcome:
        """Read-only inspection under both device reservations; no apply task."""
        return await self._submissions.inspect_playlist_sync(plan_id, backup_dir=backup_dir)

    def _reserve(self, device_ids: tuple[DeviceId, ...], task_id: TaskId) -> None:
        """Compatibility hook for tests that seed a reserved slot."""
        self._submissions.reserve(device_ids, task_id)

    def _release(self, task_id: TaskId) -> None:
        """Compatibility hook for tests that clear a reserved slot."""
        self._submissions.release(task_id)

    # ------------------------------------------------------------- cancellation

    async def request_cancellation(self, task_id: TaskId) -> TaskRecord:
        """Idempotently cancel a task and wait for transport cleanup.

        A finished task is returned unchanged. Tasks owned by another executor
        cannot be cancelled here; only a running worker of this manager can.
        """
        execution = self._submissions.executions.get(task_id)
        if execution is None:
            record = await self.get(task_id)
            if record.state.terminal:
                return record
            raise ExecutorStateError(f"task {task_id.value} is not owned by this executor; cancellation is unavailable")
        if execution.record.state.terminal:
            return execution.record
        if not execution.cancel_requested:
            execution.cancel_requested = True
            now = self._clock()
            try:
                await self._lifecycle.write(
                    execution,
                    lambda journal: journal.append_event(
                        task_id,
                        TaskEventDraft(event_type=TaskEventType.CANCEL_REQUESTED, timestamp=now, payload={}),
                    ),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                execution.journal_failure = TaskJournalError("cannot persist the cancellation request")
                logger.error("cannot record cancellation for %s: %s", task_id.value, type(exc).__name__)
        if execution.finalizing:
            await asyncio.shield(execution.done)
            return execution.record
        worker = execution.task
        if worker is not None and not worker.done():
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker
        await self._lifecycle.ensure_finished(execution)
        return execution.record

    async def await_result(self, task_id: TaskId) -> TaskOutcome:
        """Wait for the terminal state and return the full result to this caller."""
        execution = self._submissions.executions.get(task_id)
        if execution is None:
            return TaskOutcome(record=await self.get(task_id))
        outcome = await asyncio.shield(execution.done)
        if execution.journal_failure is not None:
            raise execution.journal_failure
        return outcome

    # ---------------------------------------------------------------- shutdown

    async def shutdown(self) -> None:
        """Cancel active workers, wait for their cleanup and release references."""
        await self._submissions.close()
        executions = tuple(self._submissions.executions.values())
        for execution in executions:
            worker = execution.task
            if worker is not None and not worker.done() and not execution.finalizing:
                worker.cancel()
        workers = [
            execution.task for execution in executions if execution.task is not None and not execution.task.done()
        ]
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        for execution in executions:
            await self._lifecycle.ensure_finished(execution)
        self._submissions.executions.clear()


__all__ = ["TaskManager", "TaskOutcome"]
