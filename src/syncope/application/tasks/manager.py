"""Foreground-friendly task manager: submit, progress, cancellation, recovery (ADR-0026).

The manager owns asyncio workers but no global single-task variable and no OS
lock: ownership is acquired by the composition root and execution limits are
replaceable. Terminal state is decided by the application after the transport
returns or raises, never by a terminal `ScanProgress` callback.

Every journal write of one task is serialized by a per-task lock, so a state
change and its event always land in one short transaction with a monotonic
event sequence. External transport I/O never runs inside a database
transaction, and no `AsyncSession` is shared between concurrent tasks.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, cast

from syncope.application.catalog.ports import CatalogExecutorProtocol
from syncope.application.devices.ports import (
    DeviceRegistryProtocol,
    DeviceTransportProviderProtocol,
    TransportLeaseProtocol,
)
from syncope.application.dto.catalog import CatalogScanOutcome
from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.playlists import PlaylistScanOutcome
from syncope.application.dto.sync import SyncApplyOutcome, SyncPlanOutcome
from syncope.application.dto.tasks import (
    CATALOG_PAYLOAD_VERSION,
    MATCHING_PAYLOAD_VERSION,
    PLAYLIST_PAYLOAD_VERSION,
    SYNC_PAYLOAD_VERSION,
    CatalogTaskProgress,
    MatchingTaskProgress,
    PlaylistTaskProgress,
    SyncTaskContext,
    SyncTaskProgress,
    TaskContext,
    TaskCursor,
    TaskError,
    TaskEvent,
    TaskEventDraft,
    TaskEventType,
    TaskId,
    TaskKind,
    TaskPage,
    TaskProgress,
    TaskRecord,
    TaskState,
    bounded_text,
)
from syncope.application.errors import (
    DeviceBusyError,
    DeviceDisabledError,
    DeviceNotRunnableError,
    ExecutorStateError,
    InvalidRequestError,
    SyncPlanConsumedError,
    SyncPlanNotFoundError,
    SyncPlanStorageError,
    TaskJournalError,
)
from syncope.application.matching.ports import (
    MatchingExecutorProtocol,
    MatchingOutcome,
    MatchingPreparation,
)
from syncope.application.playlists.ports import PlaylistExecutorProtocol
from syncope.application.sync.ports import StoredSyncPlan, SyncTaskExecutorProtocol
from syncope.application.tasks.diagnostics import (
    build_catalog_summary,
    build_matching_summary,
    build_playlist_summary,
    build_summary,
    build_sync_apply_summary,
    build_sync_plan_summary,
    catalog_error,
    journal_error,
    matching_error,
    playlist_error,
    scan_error,
    sync_error,
    transport_error,
)
from syncope.application.tasks.ports import (
    Clock,
    TaskIdFactory,
    TaskJournalProtocol,
    TaskUnitOfWorkFactory,
    TaskUnitOfWorkProtocol,
)
from syncope.application.tasks.recovery import recover_unfinished
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.scan import ScanProgress, ScanResult

logger = logging.getLogger(__name__)

type ProgressPresenter = Callable[
    [TaskProgress | CatalogTaskProgress | PlaylistTaskProgress | MatchingTaskProgress],
    Awaitable[None],
]


class _TransportAcquisitionError(Exception):
    """Internal marker separating connection failures from scan failures."""

    def __init__(self, original: Exception) -> None:
        super().__init__(str(original))
        self.original = original


@dataclass(frozen=True, slots=True)
class TaskOutcome:
    """Result of one task.

    `result` carries the full entry list and is available only to the caller
    that awaited the execution in this process; it is never journaled.
    """

    record: TaskRecord
    result: (
        ScanResult
        | CatalogScanOutcome
        | PlaylistScanOutcome
        | MatchingOutcome
        | SyncPlanOutcome
        | SyncApplyOutcome
        | None
    ) = None


@dataclass(slots=True)
class _Execution:
    """Runtime state of one submitted task."""

    record: TaskRecord
    done: asyncio.Future[TaskOutcome]
    entry: DeviceEntry | None = None
    matching: MatchingPreparation | None = None
    sync: StoredSyncPlan | None = None
    sync_entries: tuple[DeviceEntry, DeviceEntry] | None = None
    plan_id: str | None = None
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    journal_wakeup: asyncio.Event = field(default_factory=asyncio.Event)
    presenter_wakeup: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    latest: TaskProgress | CatalogTaskProgress | PlaylistTaskProgress | MatchingTaskProgress | SyncTaskProgress = field(
        default_factory=TaskProgress
    )
    presenter: ProgressPresenter | None = None
    cancel_requested: bool = False
    finalizing: bool = False
    journal_failure: TaskJournalError | None = None

    def stopping(self) -> bool:
        """Read the stop flag again after an asynchronous write or wait."""
        return self.finalizing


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
        self._catalog = catalog
        self._playlists = playlists
        self._matching = matching
        self._sync = sync
        self._clock = clock
        self._monotonic = monotonic
        self._progress_interval = progress_interval
        self._cleanup_timeout = cleanup_timeout
        self._id_factory = id_factory or (lambda: TaskId(uuid.uuid4().hex))
        self._limiter = asyncio.Semaphore(max_concurrent) if max_concurrent is not None else None
        self._executions: dict[TaskId, _Execution] = {}
        self._reservations: dict[DeviceId, TaskId] = {}
        self._submission_lock = asyncio.Lock()
        self._closing = False

    # ------------------------------------------------------------------ reads

    async def recover(self) -> tuple[TaskRecord, ...]:
        """Interrupt leftover unfinished tasks once, after ownership was acquired."""
        return await recover_unfinished(self._uow_factory, self._clock)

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

    # ----------------------------------------------------------------- submit

    def validate_scan(self, device_id: DeviceId) -> DeviceEntry:
        """Reject invalid requests before any task is created."""
        if self._closing:
            raise ExecutorStateError("the task manager is shutting down")
        entry = self._registry.get(device_id)
        if not entry.enabled:
            raise DeviceDisabledError(f"device {device_id.value!r} is disabled")
        if entry.config_error is not None:
            raise DeviceNotRunnableError(f"device {device_id.value!r} is misconfigured: {entry.config_error}")
        if entry.device is None:
            raise DeviceNotRunnableError(f"device {device_id.value!r} has no usable descriptor")
        reason = self._transports.unavailable_reason(entry)
        if reason is not None:
            raise DeviceNotRunnableError(f"device {device_id.value!r} cannot be scanned: {reason}")
        if device_id in self._reservations:
            raise DeviceBusyError(f"device {device_id.value!r} is reserved by another task")
        for execution in self._executions.values():
            if (
                execution.entry is not None
                and execution.entry.device_id == device_id
                and execution.task is not None
                and not execution.task.done()
            ):
                raise DeviceBusyError(f"a scan of device {device_id.value!r} is already running")
        return entry

    async def submit_scan(
        self,
        device_id: DeviceId,
        *,
        on_progress: ProgressPresenter | None = None,
    ) -> TaskRecord:
        """Serialize validation and durable submission to prevent duplicate active devices."""
        async with self._submission_lock:
            return await self._submit_scan(device_id, on_progress=on_progress)

    async def _submit_scan(
        self,
        device_id: DeviceId,
        *,
        on_progress: ProgressPresenter | None = None,
    ) -> TaskRecord:
        """Persist a `pending` task, then start its worker.

        A failed initial commit means no task is started and no transport is
        touched. The id is returned immediately; use `await_result` to wait.
        """
        entry = self.validate_scan(device_id)
        now = self._clock()
        task_id = self._id_factory()
        self._reserve((device_id,), task_id)
        assert entry.device is not None
        context = TaskContext(
            device_id=entry.device_id,
            device_name=entry.name,
            device_kind=entry.kind,
            roots=tuple((root.slot, root.raw) for root in entry.roots),
            excluded=tuple((root.slot, root.raw) for root in entry.excluded),
            options=entry.options,
            fingerprint=entry.fingerprint,
        )
        record = TaskRecord(
            task_id=task_id,
            kind=TaskKind.DEVICE_SCAN,
            device_id=entry.device_id,
            state=TaskState.PENDING,
            version=1,
            created_at=now,
            updated_at=now,
            context=context,
        )
        try:
            async with self._uow_factory() as uow:
                await uow.tasks.create(
                    record,
                    TaskEventDraft(
                        event_type=TaskEventType.CREATED,
                        timestamp=now,
                        payload={"device_id": entry.device_id.value, "kind": TaskKind.DEVICE_SCAN.value},
                    ),
                )
                await uow.commit()
        except asyncio.CancelledError:
            self._release(task_id)
            raise
        except Exception as exc:
            self._release(task_id)
            raise TaskJournalError(f"cannot create the task journal entry ({type(exc).__name__})") from exc
        execution = _Execution(
            entry=entry,
            record=record,
            done=asyncio.get_running_loop().create_future(),
            presenter=on_progress,
        )
        self._executions[task_id] = execution
        execution.task = asyncio.create_task(self._run(execution), name=f"syncope-scan-{task_id.value}")
        return record

    async def submit_catalog_scan(
        self,
        device_id: DeviceId,
        *,
        on_progress: ProgressPresenter | None = None,
    ) -> TaskRecord:
        """Submit a music catalog scan for any enabled device."""
        async with self._submission_lock:
            return await self._submit_catalog_scan(device_id, on_progress=on_progress)

    async def _submit_catalog_scan(
        self,
        device_id: DeviceId,
        *,
        on_progress: ProgressPresenter | None = None,
    ) -> TaskRecord:
        if self._catalog is None:
            raise ExecutorStateError("catalog scans are unavailable in this runtime")
        entry = self.validate_scan(device_id)
        now = self._clock()
        task_id = self._id_factory()
        self._reserve((device_id,), task_id)
        context = self._catalog.context(entry)
        record = TaskRecord(
            task_id=task_id,
            kind=TaskKind.CATALOG_SCAN,
            device_id=entry.device_id,
            state=TaskState.PENDING,
            version=1,
            created_at=now,
            updated_at=now,
            context=context,
            payload_version=CATALOG_PAYLOAD_VERSION,
        )
        try:
            async with self._uow_factory() as uow:
                await uow.tasks.create(
                    record,
                    TaskEventDraft(
                        event_type=TaskEventType.CREATED,
                        timestamp=now,
                        payload={"device_id": entry.device_id.value, "kind": TaskKind.CATALOG_SCAN.value},
                    ),
                )
                await uow.commit()
        except asyncio.CancelledError:
            self._release(task_id)
            raise
        except Exception as exc:
            self._release(task_id)
            raise TaskJournalError(f"cannot create the task journal entry ({type(exc).__name__})") from exc
        execution = _Execution(
            entry=entry,
            record=record,
            done=asyncio.get_running_loop().create_future(),
            latest=CatalogTaskProgress(),
            presenter=on_progress,
        )
        self._executions[task_id] = execution
        execution.task = asyncio.create_task(self._run(execution), name=f"syncope-catalog-{task_id.value}")
        return record

    async def submit_playlist_scan(
        self,
        device_id: DeviceId,
        *,
        on_progress: ProgressPresenter | None = None,
    ) -> TaskRecord:
        """Submit a playlist import for any enabled device."""
        async with self._submission_lock:
            return await self._submit_playlist_scan(device_id, on_progress=on_progress)

    async def _submit_playlist_scan(
        self,
        device_id: DeviceId,
        *,
        on_progress: ProgressPresenter | None = None,
    ) -> TaskRecord:
        if self._playlists is None:
            raise ExecutorStateError("playlist scans are unavailable in this runtime")
        entry = self.validate_scan(device_id)
        now = self._clock()
        task_id = self._id_factory()
        self._reserve((device_id,), task_id)
        context = self._playlists.context(entry)
        record = TaskRecord(
            task_id=task_id,
            kind=TaskKind.PLAYLIST_SCAN,
            device_id=entry.device_id,
            state=TaskState.PENDING,
            version=1,
            created_at=now,
            updated_at=now,
            context=context,
            payload_version=PLAYLIST_PAYLOAD_VERSION,
        )
        try:
            async with self._uow_factory() as uow:
                await uow.tasks.create(
                    record,
                    TaskEventDraft(
                        event_type=TaskEventType.CREATED,
                        timestamp=now,
                        payload={"device_id": entry.device_id.value, "kind": TaskKind.PLAYLIST_SCAN.value},
                    ),
                )
                await uow.commit()
        except asyncio.CancelledError:
            self._release(task_id)
            raise
        except Exception as exc:
            self._release(task_id)
            raise TaskJournalError(f"cannot create the task journal entry ({type(exc).__name__})") from exc
        execution = _Execution(
            entry=entry,
            record=record,
            done=asyncio.get_running_loop().create_future(),
            latest=PlaylistTaskProgress(),
            presenter=on_progress,
        )
        self._executions[task_id] = execution
        execution.task = asyncio.create_task(self._run(execution), name=f"syncope-playlists-{task_id.value}")
        return record

    async def submit_matching(
        self,
        local_device_id: DeviceId,
        remote_device_id: DeviceId,
        *,
        pair_id: str | None = None,
        on_progress: ProgressPresenter | None = None,
    ) -> TaskRecord:
        """Submit a durable matching run without acquiring any transport."""
        async with self._submission_lock:
            return await self._submit_matching(
                local_device_id,
                remote_device_id,
                pair_id=pair_id,
                on_progress=on_progress,
            )

    async def _submit_matching(
        self,
        local_device_id: DeviceId,
        remote_device_id: DeviceId,
        *,
        pair_id: str | None,
        on_progress: ProgressPresenter | None,
    ) -> TaskRecord:
        if self._matching is None:
            raise ExecutorStateError("matching is unavailable in this runtime")
        if self._closing:
            raise ExecutorStateError("the task manager is shutting down")
        local = self._registry.get(local_device_id)
        remote = self._registry.get(remote_device_id)
        preparation = self._matching.prepare(local, remote, pair_id)
        now = self._clock()
        task_id = self._id_factory()
        self._reserve((local_device_id, remote_device_id), task_id)
        record = TaskRecord(
            task_id=task_id,
            kind=TaskKind.MATCHING,
            device_id=local_device_id,
            state=TaskState.PENDING,
            version=1,
            created_at=now,
            updated_at=now,
            context=preparation.context,
            payload_version=MATCHING_PAYLOAD_VERSION,
        )
        try:
            async with self._uow_factory() as uow:
                await uow.tasks.create(
                    record,
                    TaskEventDraft(
                        event_type=TaskEventType.CREATED,
                        timestamp=now,
                        payload={
                            "device_id": local_device_id.value,
                            "remote_device_id": remote_device_id.value,
                            "kind": TaskKind.MATCHING.value,
                            "pair_id": preparation.scope.pair_id,
                        },
                    ),
                )
                await uow.commit()
        except asyncio.CancelledError:
            self._release(task_id)
            raise
        except Exception as exc:
            self._release(task_id)
            raise TaskJournalError(f"cannot create the task journal entry ({type(exc).__name__})") from exc
        execution = _Execution(
            record=record,
            done=asyncio.get_running_loop().create_future(),
            matching=preparation,
            latest=MatchingTaskProgress(),
            presenter=on_progress,
        )
        self._executions[task_id] = execution
        execution.task = asyncio.create_task(self._run(execution), name=f"syncope-matching-{task_id.value}")
        return record

    def _reserve(self, device_ids: tuple[DeviceId, ...], task_id: TaskId) -> None:
        """Reserve both device ids under the submission lock before any pending row."""
        for device_id in device_ids:
            owner = self._reservations.get(device_id)
            if owner is not None and owner != task_id:
                raise DeviceBusyError(f"device {device_id.value!r} is reserved by another task")
        for device_id in device_ids:
            self._reservations[device_id] = task_id

    def _release(self, task_id: TaskId) -> None:
        """Release every reservation owned by a terminal task."""
        for device_id, owner in list(self._reservations.items()):
            if owner == task_id:
                del self._reservations[device_id]

    async def submit_sync_plan(
        self,
        left: DeviceId,
        right: DeviceId,
        *,
        slot: str | None = None,
        pair_id: str | None = None,
        on_progress: ProgressPresenter | None = None,
    ) -> TaskRecord:
        """Serialize reservation and durable planning submission."""
        async with self._submission_lock:
            return await self._submit_sync_plan(
                left,
                right,
                slot=slot,
                pair_id=pair_id,
                on_progress=on_progress,
            )

    async def _submit_sync_plan(
        self,
        left: DeviceId,
        right: DeviceId,
        *,
        slot: str | None,
        pair_id: str | None,
        on_progress: ProgressPresenter | None,
    ) -> TaskRecord:
        if self._sync is None:
            raise ExecutorStateError("sync planning is unavailable in this runtime")
        if self._closing:
            raise ExecutorStateError("the task manager is shutting down")
        if left == right:
            raise InvalidRequestError("sync requires two different devices")
        left_entry = self.validate_scan(left)
        right_entry = self.validate_scan(right)
        task_id = self._id_factory()
        plan_id = uuid.uuid4().hex
        self._reserve((left, right), task_id)
        try:
            context = await self._sync.prepare(
                left_entry,
                right_entry,
                slot=slot,
                pair_id=pair_id,
                plan_id=plan_id,
            )
            if not isinstance(context, SyncTaskContext):
                raise ExecutorStateError("sync preparation returned an invalid context")
            context = replace(context, plan_id=plan_id)
            now = self._clock()
            record = TaskRecord(
                task_id=task_id,
                kind=TaskKind.SYNC_PLAN,
                device_id=left,
                state=TaskState.PENDING,
                version=1,
                created_at=now,
                updated_at=now,
                context=context,
                payload_version=SYNC_PAYLOAD_VERSION,
            )
            async with self._uow_factory() as uow:
                await uow.tasks.create(
                    record,
                    TaskEventDraft(
                        event_type=TaskEventType.CREATED,
                        timestamp=now,
                        payload={
                            "device_id": left.value,
                            "right_device_id": right.value,
                            "kind": TaskKind.SYNC_PLAN.value,
                            "plan_id": plan_id,
                        },
                    ),
                )
                await uow.commit()
        except BaseException:
            self._release(task_id)
            raise
        execution = _Execution(
            entry=left_entry,
            record=record,
            done=asyncio.get_running_loop().create_future(),
            latest=SyncTaskProgress(),
            presenter=on_progress,
            sync_entries=(left_entry, right_entry),
            plan_id=plan_id,
        )
        self._executions[task_id] = execution
        execution.task = asyncio.create_task(self._run(execution), name=f"syncope-sync-plan-{task_id.value}")
        return record

    async def submit_sync_apply(
        self,
        plan_id: str,
        *,
        on_progress: ProgressPresenter | None = None,
    ) -> TaskRecord:
        """Claim a sealed plan and create one pending apply task atomically."""
        async with self._submission_lock:
            return await self._submit_sync_apply(plan_id, on_progress=on_progress)

    async def _submit_sync_apply(
        self,
        plan_id: str,
        *,
        on_progress: ProgressPresenter | None,
    ) -> TaskRecord:
        if self._sync is None:
            raise ExecutorStateError("sync apply is unavailable in this runtime")
        if self._closing:
            raise ExecutorStateError("the task manager is shutting down")
        async with self._uow_factory() as uow:
            stored = await uow.sync.get(plan_id)
        if stored is None:
            raise SyncPlanNotFoundError(f"unknown or unusable sync plan: {plan_id}")
        if stored.apply_task_id is not None:
            raise SyncPlanConsumedError(f"sync plan is already claimed: {plan_id}")
        plan = stored.plan
        if plan.blockers:
            raise SyncPlanStorageError("sync plan has global blockers")
        left_entry = self.validate_scan(plan.left_device_id)
        right_entry = self.validate_scan(plan.right_device_id)
        task_id = self._id_factory()
        self._reserve((plan.left_device_id, plan.right_device_id), task_id)
        context = SyncTaskContext(
            left_device_id=plan.left_device_id,
            right_device_id=plan.right_device_id,
            topology=plan.topology.value,
            structure_mode=plan.structure_mode.value,
            leader_device_id=plan.leader_device_id,
            pair_id=plan.scope.pair_id,
            slot=plan.scope.slot,
            plan_id=plan.plan_id,
            source_fingerprint=plan.left_fingerprint,
            target_fingerprint=plan.right_fingerprint,
            config_fingerprint=plan.config_fingerprint,
            algorithm_version=2,
        )
        now = self._clock()
        record = TaskRecord(
            task_id=task_id,
            kind=TaskKind.SYNC_APPLY,
            device_id=plan.left_device_id,
            state=TaskState.PENDING,
            version=1,
            created_at=now,
            updated_at=now,
            context=context,
            payload_version=SYNC_PAYLOAD_VERSION,
        )
        try:
            async with self._uow_factory() as uow:
                await uow.tasks.create(
                    record,
                    TaskEventDraft(
                        event_type=TaskEventType.CREATED,
                        timestamp=now,
                        payload={
                            "device_id": plan.left_device_id.value,
                            "right_device_id": plan.right_device_id.value,
                            "kind": TaskKind.SYNC_APPLY.value,
                            "plan_id": plan.plan_id,
                        },
                    ),
                )
                claimed = await uow.sync.claim(plan.plan_id, task_id, len(plan.actions))
                if not claimed:
                    raise SyncPlanConsumedError(f"sync plan is already claimed: {plan_id}")
                await uow.commit()
        except BaseException:
            self._release(task_id)
            raise
        execution = _Execution(
            entry=left_entry,
            record=record,
            done=asyncio.get_running_loop().create_future(),
            latest=SyncTaskProgress(actions_total=len(plan.actions)),
            presenter=on_progress,
            sync=replace(stored, apply_task_id=task_id),
            sync_entries=(left_entry, right_entry),
            plan_id=plan.plan_id,
        )
        self._executions[task_id] = execution
        execution.task = asyncio.create_task(self._run(execution), name=f"syncope-sync-apply-{task_id.value}")
        return record

    # ------------------------------------------------------------- cancellation

    async def request_cancellation(self, task_id: TaskId) -> TaskRecord:
        """Idempotently cancel a task and wait for transport cleanup.

        A finished task is returned unchanged. Tasks owned by another executor
        cannot be cancelled here; only a running worker of this manager can.
        """
        execution = self._executions.get(task_id)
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
                await self._write(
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
        await self._ensure_finished(execution)
        return execution.record

    async def await_result(self, task_id: TaskId) -> TaskOutcome:
        """Wait for the terminal state and return the full result to this caller."""
        execution = self._executions.get(task_id)
        if execution is None:
            return TaskOutcome(record=await self.get(task_id))
        outcome = await asyncio.shield(execution.done)
        if execution.journal_failure is not None:
            raise execution.journal_failure
        return outcome

    # ---------------------------------------------------------------- shutdown

    async def shutdown(self) -> None:
        """Cancel active workers, wait for their cleanup and release references."""
        async with self._submission_lock:
            self._closing = True
            executions = tuple(self._executions.values())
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
            await self._ensure_finished(execution)
        self._executions.clear()

    # ------------------------------------------------------------------ worker

    async def _run(self, execution: _Execution) -> None:
        result: (
            ScanResult
            | CatalogScanOutcome
            | PlaylistScanOutcome
            | MatchingOutcome
            | SyncPlanOutcome
            | SyncApplyOutcome
            | None
        ) = None
        failure: TaskError | None = None
        succeeded = False
        started = False
        cancelled = False
        catalog_task = execution.record.kind is TaskKind.CATALOG_SCAN
        playlist_task = execution.record.kind is TaskKind.PLAYLIST_SCAN
        matching_task = execution.record.kind is TaskKind.MATCHING
        sync_plan_task = execution.record.kind is TaskKind.SYNC_PLAN
        sync_apply_task = execution.record.kind is TaskKind.SYNC_APPLY
        managed_task = catalog_task or playlist_task
        try:
            if self._limiter is not None:
                await self._limiter.acquire()
            try:
                await self._mark_running(execution)
                started = True
                journal_pump = None if managed_task else asyncio.create_task(self._journal_pump(execution))
                presenter_pump = (
                    asyncio.create_task(self._presenter_pump(execution)) if execution.presenter is not None else None
                )
                try:
                    if sync_plan_task:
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
                            on_progress=self._sync_progress_callback(execution),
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
                            on_progress=self._sync_progress_callback(execution),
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
                            on_progress=self._matching_progress_callback(execution),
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
                            raise _TransportAcquisitionError(exc) from exc
                        try:
                            if catalog_task:
                                if self._catalog is None:
                                    raise ExecutorStateError("catalog scans are unavailable in this runtime")
                                result = await self._catalog.execute(
                                    entry,
                                    lease.device,
                                    task_id=execution.record.task_id,
                                    on_progress=self._catalog_progress_callback(execution),
                                    is_stopping=lambda: execution.finalizing,
                                )
                            elif playlist_task:
                                if self._playlists is None:
                                    raise ExecutorStateError("playlist scans are unavailable in this runtime")
                                result = await self._playlists.execute(
                                    entry,
                                    lease.device,
                                    task_id=execution.record.task_id,
                                    on_progress=self._playlist_progress_callback(execution),
                                    is_stopping=lambda: execution.finalizing,
                                )
                            else:
                                result = await lease.device.full_scan(on_progress=self._progress_callback(execution))
                            succeeded = True
                            # No await between the transport return and this flag:
                            # a later cancellation request cannot undo the result.
                            execution.finalizing = True
                        finally:
                            try:
                                await self._protected(lease.aclose())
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
        except _TransportAcquisitionError as exc:
            failure = transport_error(exc.original)
        except Exception as exc:
            if catalog_task:
                failure = catalog_error(exc)
            elif playlist_task:
                failure = playlist_error(exc)
            elif matching_task:
                failure = matching_error(exc)
            elif sync_plan_task or sync_apply_task:
                failure = sync_error(exc)
            else:
                failure = scan_error(exc)
        execution.finalizing = True
        if execution.journal_failure is not None:
            succeeded = False
            failure = journal_error(execution.journal_failure)
        await self._finish(
            execution,
            succeeded=succeeded,
            started=started,
            cancelled=cancelled,
            result=result,
            failure=failure,
        )

    async def _mark_running(self, execution: _Execution) -> None:
        record = execution.record
        started = record.start(self._clock())
        await self._write(
            execution,
            lambda journal: journal.transition(
                started,
                expected_state=record.state,
                expected_version=record.version,
                event=TaskEventDraft(event_type=TaskEventType.STARTED, timestamp=started.updated_at, payload={}),
            ),
        )
        execution.record = started

    def _progress_callback(self, execution: _Execution) -> Callable[[ScanProgress], Awaitable[None]]:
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

    def _catalog_progress_callback(self, execution: _Execution) -> Callable[[CatalogTaskProgress], None]:
        def on_progress(progress: CatalogTaskProgress) -> None:
            # The catalog service commits counters and tracks atomically before
            # publishing them; the presenter is woken without awaiting.
            current = execution.latest
            execution.latest = current.merged(progress) if isinstance(current, CatalogTaskProgress) else progress
            execution.presenter_wakeup.set()

        return on_progress

    def _playlist_progress_callback(self, execution: _Execution) -> Callable[[PlaylistTaskProgress], None]:
        def on_progress(progress: PlaylistTaskProgress) -> None:
            # The playlist service commits counters and entries atomically before
            # publishing them; the presenter is woken without awaiting.
            execution.latest = progress
            execution.presenter_wakeup.set()

        return on_progress

    def _matching_progress_callback(self, execution: _Execution) -> Callable[[MatchingTaskProgress], None]:
        def on_progress(progress: MatchingTaskProgress) -> None:
            # Matching is read-only; the journal pump persists the latest counters.
            current = execution.latest
            execution.latest = current.merged(progress) if isinstance(current, MatchingTaskProgress) else progress
            execution.journal_wakeup.set()
            execution.presenter_wakeup.set()

        return on_progress

    def _sync_progress_callback(self, execution: _Execution) -> Callable[[SyncTaskProgress], None]:
        def on_progress(progress: SyncTaskProgress) -> None:
            current = execution.latest
            execution.latest = current.merged(progress) if isinstance(current, SyncTaskProgress) else progress
            execution.journal_wakeup.set()
            execution.presenter_wakeup.set()

        return on_progress

    async def _journal_pump(self, execution: _Execution) -> None:
        last_write = self._monotonic() - self._progress_interval
        while True:
            await execution.journal_wakeup.wait()
            execution.journal_wakeup.clear()
            if execution.stopping():
                return
            if execution.record.state is not TaskState.RUNNING:
                continue
            delay = self._progress_interval - (self._monotonic() - last_write)
            if delay > 0:
                await asyncio.sleep(delay)
            if execution.finalizing:
                return
            await self._write_progress(execution)
            last_write = self._monotonic()

    async def _write_progress(self, execution: _Execution) -> None:
        now = self._clock()
        progress = execution.latest
        try:
            await self._write(
                execution, lambda journal: journal.write_progress(execution.record.task_id, progress, now)
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            execution.journal_failure = TaskJournalError(f"cannot persist scan progress ({type(exc).__name__})")
            if execution.task is not None and not execution.finalizing:
                execution.task.cancel()

    async def _presenter_pump(self, execution: _Execution) -> None:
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

    async def _finish(
        self,
        execution: _Execution,
        *,
        succeeded: bool,
        started: bool,
        cancelled: bool,
        result: ScanResult
        | CatalogScanOutcome
        | PlaylistScanOutcome
        | MatchingOutcome
        | SyncPlanOutcome
        | SyncApplyOutcome
        | None,
        failure: TaskError | None,
    ) -> None:
        outcome: TaskOutcome | None = None
        if not started and not cancelled:
            # The running-state commit failed: leave the record for recovery.
            execution.journal_failure = execution.journal_failure or TaskJournalError(
                "cannot persist the running state; the task was left unfinished for recovery"
            )
        else:
            try:
                outcome = await self._protected(
                    self._finalize(execution, succeeded=succeeded, result=result, failure=failure)
                )
            except TaskJournalError as exc:
                execution.journal_failure = exc
        if outcome is None:
            outcome = TaskOutcome(record=execution.record, result=None)
        self._release(execution.record.task_id)
        if not execution.done.done():
            execution.done.set_result(outcome)

    async def _ensure_finished(self, execution: _Execution) -> None:
        """Finish a worker that was cancelled before its body ever ran."""
        if execution.done.done():
            return
        try:
            outcome = await self._protected(self._finalize(execution, succeeded=False, result=None, failure=None))
        except TaskJournalError as exc:
            execution.journal_failure = exc
            outcome = TaskOutcome(record=execution.record, result=None)
        self._release(execution.record.task_id)
        if not execution.done.done():
            execution.done.set_result(outcome)

    async def _finalize(
        self,
        execution: _Execution,
        *,
        succeeded: bool,
        result: ScanResult
        | CatalogScanOutcome
        | PlaylistScanOutcome
        | MatchingOutcome
        | SyncPlanOutcome
        | SyncApplyOutcome
        | None,
        failure: TaskError | None,
    ) -> TaskOutcome:
        now = self._clock()

        async def operation(uow: TaskUnitOfWorkProtocol) -> TaskOutcome:
            # Re-read inside the write transaction: a cancellation delivered
            # right after the running-state commit must not cause a conflict.
            journal = uow.tasks
            current = await journal.get(execution.record.task_id)
            if current.state.terminal:
                return TaskOutcome(record=current, result=None)
            outcome_result: (
                ScanResult
                | CatalogScanOutcome
                | PlaylistScanOutcome
                | MatchingOutcome
                | SyncPlanOutcome
                | SyncApplyOutcome
                | None
            ) = None
            if isinstance(result, SyncPlanOutcome):
                duration = (now - (current.started_at or current.created_at)).total_seconds()
                summary = build_sync_plan_summary(result, duration)
                progress = (
                    execution.latest
                    if isinstance(execution.latest, SyncTaskProgress)
                    else SyncTaskProgress(actions_total=len(result.plan.actions))
                )
                updated = replace(current.succeed(now, summary), progress=progress)
                await uow.sync.save(current.task_id, result.plan)
                await journal.transition(
                    updated,
                    expected_state=current.state,
                    expected_version=current.version,
                    event=TaskEventDraft(
                        event_type=TaskEventType.SUCCEEDED,
                        timestamp=now,
                        payload={
                            "plan_id": result.plan.plan_id,
                            "plan_fingerprint": result.plan.plan_fingerprint,
                            "actions_total": summary.actions_total,
                            "conflicts": summary.conflicts,
                            "complete": summary.complete,
                            "apply_available": result.apply_available,
                        },
                    ),
                )
                return TaskOutcome(record=updated, result=result)
            if isinstance(result, SyncApplyOutcome):
                plan = execution.sync.plan if execution.sync is not None else None
                if plan is None:
                    raise TaskJournalError("sync apply outcome has no stored plan")
                duration = (now - (current.started_at or current.created_at)).total_seconds()
                summary = build_sync_apply_summary(result, plan, duration)
                progress = (
                    execution.latest
                    if isinstance(execution.latest, SyncTaskProgress)
                    else SyncTaskProgress(actions_total=len(plan.actions))
                )
                if result.error is None:
                    updated = replace(current.succeed(now, summary), progress=progress)
                    event_type = TaskEventType.SUCCEEDED
                    apply_payload = {
                        "plan_id": plan.plan_id,
                        "completed": summary.completed,
                        "failed": summary.failed,
                        "uncertain": summary.uncertain,
                        "complete": summary.complete,
                        "requires_new_plan": summary.requires_new_plan,
                    }
                else:
                    updated = replace(current.fail(now, result.error), progress=progress, summary=summary)
                    event_type = TaskEventType.FAILED
                    apply_payload = {
                        "code": result.error.code,
                        "message": result.error.message,
                        "plan_id": plan.plan_id,
                        "uncertain": result.uncertain,
                        "requires_new_plan": result.requires_new_plan,
                    }
                await journal.transition(
                    updated,
                    expected_state=current.state,
                    expected_version=current.version,
                    event=TaskEventDraft(event_type=event_type, timestamp=now, payload=apply_payload),
                )
                return TaskOutcome(record=updated, result=result)
            if succeeded and result is not None:
                started_at = current.started_at or current.created_at
                duration = (now - started_at).total_seconds()
                if isinstance(result, MatchingOutcome):
                    matching_summary = build_matching_summary(result, duration)
                    matching_latest = (
                        execution.latest if isinstance(execution.latest, MatchingTaskProgress) else result.progress
                    )
                    updated = replace(current.succeed(now, matching_summary), progress=matching_latest)
                    event_type = TaskEventType.SUCCEEDED
                    payload: dict[str, Any] = {
                        "local_loaded": matching_summary.local_loaded,
                        "remote_loaded": matching_summary.remote_loaded,
                        "rule_checks": matching_summary.rule_checks,
                        "candidate_pairs": matching_summary.candidate_pairs,
                        "accepted": matching_summary.accepted,
                        "rejected": matching_summary.rejected,
                        "unmatched_local": matching_summary.unmatched_local,
                        "unmatched_remote": matching_summary.unmatched_remote,
                        "complete": matching_summary.complete,
                    }
                elif isinstance(result, CatalogScanOutcome):
                    catalog_summary = build_catalog_summary(result, duration)
                    updated = replace(current.succeed(now, catalog_summary), progress=execution.latest)
                    event_type = TaskEventType.SUCCEEDED
                    payload = {
                        "scanned": catalog_summary.scanned,
                        "eligible": catalog_summary.eligible,
                        "processed": catalog_summary.processed,
                        "created": catalog_summary.created,
                        "updated": catalog_summary.updated,
                        "skipped": catalog_summary.skipped,
                        "metadata_errors": catalog_summary.metadata_errors,
                        "hash_errors": catalog_summary.hash_errors,
                        "complete": catalog_summary.complete,
                    }
                elif isinstance(result, PlaylistScanOutcome):
                    playlist_summary = build_playlist_summary(result, duration)
                    playlist_latest = (
                        execution.latest
                        if isinstance(execution.latest, PlaylistTaskProgress)
                        else PlaylistTaskProgress()
                    )
                    updated = replace(current.succeed(now, playlist_summary), progress=playlist_latest)
                    event_type = TaskEventType.SUCCEEDED
                    payload = {
                        "scanned": playlist_summary.scanned,
                        "candidates": playlist_summary.candidates,
                        "processed": playlist_summary.processed,
                        "created": playlist_summary.created,
                        "updated": playlist_summary.updated,
                        "skipped": playlist_summary.skipped,
                        "entries_resolved": playlist_summary.entries_resolved,
                        "entries_skipped": playlist_summary.entries_skipped,
                        "complete": playlist_summary.complete,
                    }
                else:
                    if not isinstance(execution.latest, TaskProgress):
                        raise TaskJournalError("a device scan produced catalog progress")
                    assert isinstance(result, ScanResult)
                    scan_summary = build_summary(result, execution.latest, duration)
                    final_progress = execution.latest.merged(
                        TaskProgress(files=len(result.entries), issues=len(result.issues))
                    )
                    updated = replace(current.succeed(now, scan_summary), progress=final_progress)
                    event_type = TaskEventType.SUCCEEDED
                    payload = {
                        "files": scan_summary.files,
                        "issues": scan_summary.issues,
                        "complete": scan_summary.complete,
                    }
                outcome_result = result
            elif failure is not None and current.state is TaskState.RUNNING:
                updated = replace(current.fail(now, failure), progress=execution.latest)
                event_type = TaskEventType.FAILED
                payload = {"code": failure.code, "message": failure.message}
            else:
                updated = replace(current.cancel(now), progress=execution.latest)
                event_type = TaskEventType.CANCELLED
                payload = {"reason": "requested" if execution.cancel_requested else "shutdown"}
            await journal.transition(
                updated,
                expected_state=current.state,
                expected_version=current.version,
                event=TaskEventDraft(event_type=event_type, timestamp=now, payload=payload),
            )
            return TaskOutcome(record=updated, result=outcome_result)

        try:
            outcome = await self._write_uow(execution, operation)
            execution.record = outcome.record
            return outcome
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise TaskJournalError(
                f"cannot persist the terminal state of task {execution.record.task_id.value}; "
                f"the unfinished record is left for recovery ({type(exc).__name__})"
            ) from exc

    async def _protected[T](self, operation: Coroutine[Any, Any, T]) -> T:
        """Run terminal cleanup shielded from cancellation, with a hard deadline."""
        task = asyncio.create_task(operation)
        deadline = asyncio.get_running_loop().time() + self._cleanup_timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
                raise TaskJournalError("timed out while writing the terminal task state")
            try:
                return await asyncio.wait_for(asyncio.shield(task), remaining)
            except TimeoutError:
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
                raise TaskJournalError("timed out while writing the terminal task state") from None
            except asyncio.CancelledError:
                if task.done():
                    return task.result()
                # The worker is already being cancelled; the write must finish.
                continue

    async def _write_uow[T](
        self,
        execution: _Execution,
        operation: Callable[[TaskUnitOfWorkProtocol], Awaitable[T]],
    ) -> T:
        async with execution.write_lock, self._uow_factory() as uow:
            result = await operation(uow)
            await uow.commit()
            return result

    async def _write[T](self, execution: _Execution, operation: Callable[[TaskJournalProtocol], Awaitable[T]]) -> T:
        return await self._write_uow(execution, lambda uow: operation(uow.tasks))
