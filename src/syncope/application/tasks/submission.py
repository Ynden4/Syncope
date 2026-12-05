"""Serialized submission of every task kind and device reservations."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime

from syncope.application.catalog.ports import CatalogExecutorProtocol
from syncope.application.catalog_sync.ports import SyncTaskExecutorProtocol
from syncope.application.devices.ports import (
    DeviceRegistryProtocol,
    DeviceTransportProviderProtocol,
)
from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.tasks import (
    CATALOG_PAYLOAD_VERSION,
    MATCHING_PAYLOAD_VERSION,
    PLAYLIST_PAYLOAD_VERSION,
    CatalogTaskContext,
    CatalogTaskProgress,
    FullSyncTaskContext,
    FullSyncTaskProgress,
    MatchingTaskContext,
    MatchingTaskProgress,
    PlaylistSyncTaskContext,
    PlaylistTaskContext,
    PlaylistTaskProgress,
    SyncTaskContext,
    TaskContext,
    TaskEventDraft,
    TaskEventType,
    TaskId,
    TaskKind,
    TaskRecord,
    TaskState,
)
from syncope.application.errors import (
    DeviceBusyError,
    DeviceDisabledError,
    DeviceNotRunnableError,
    ExecutorStateError,
    InvalidTaskDataError,
    TaskJournalError,
)
from syncope.application.full_sync.models import FullSyncPlan
from syncope.application.matching.ports import MatchingExecutorProtocol
from syncope.application.playlists.ports import PlaylistExecutorProtocol
from syncope.application.playlists.sync.ports import (
    PlaylistSyncTaskExecutorProtocol,
)
from syncope.application.tasks.contexts import (
    catalog_context,
    playlist_context,
    scan_context,
)
from syncope.application.tasks.execution import (
    ProgressPresenter,
    TaskExecution,
)
from syncope.application.tasks.ports import Clock, TaskIdFactory, TaskUnitOfWorkFactory
from syncope.application.tasks.runner import TaskRunner
from syncope.application.tasks.submission_sync import SyncTaskSubmissions
from syncope.domain.devices.models import DeviceId

logger = logging.getLogger(__name__)


class TaskSubmissionService(SyncTaskSubmissions):
    """Front door for creating tasks; all state is guarded by one submission lock."""

    def __init__(
        self,
        *,
        uow_factory: TaskUnitOfWorkFactory,
        registry: DeviceRegistryProtocol,
        transports: DeviceTransportProviderProtocol,
        runner: TaskRunner,
        clock: Clock,
        id_factory: TaskIdFactory,
        catalog: CatalogExecutorProtocol | None = None,
        playlists: PlaylistExecutorProtocol | None = None,
        matching: MatchingExecutorProtocol | None = None,
        sync: SyncTaskExecutorProtocol | None = None,
        playlist_sync: PlaylistSyncTaskExecutorProtocol | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._registry = registry
        self._transports = transports
        self._runner = runner
        self._clock = clock
        self._id_factory = id_factory
        self._catalog = catalog
        self._playlists = playlists
        self._matching = matching
        self._sync = sync
        self._playlist_sync = playlist_sync
        self._executions: dict[TaskId, TaskExecution] = {}
        self._reservations: dict[DeviceId, TaskId] = {}
        self._submission_lock = asyncio.Lock()
        self._closing = False

    @property
    def executions(self) -> dict[TaskId, TaskExecution]:
        """Live executions owned by this manager."""
        return self._executions

    @property
    def closing(self) -> bool:
        return self._closing

    async def close(self) -> None:
        """Reject new submissions; the caller still cancels live workers."""
        async with self._submission_lock:
            self._closing = True

    def validate_scan(
        self,
        device_id: DeviceId,
        *,
        allowed_reservation: TaskId | None = None,
    ) -> DeviceEntry:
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
        reserved_by = self._reservations.get(device_id)
        if reserved_by is not None and reserved_by != allowed_reservation:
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
        record = self._record(entry, task_id, TaskKind.DEVICE_SCAN, now, scan_context(entry))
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
            self.release(task_id)
            raise
        except Exception as exc:
            self.release(task_id)
            raise TaskJournalError(f"cannot create the task journal entry ({type(exc).__name__})") from exc
        execution = TaskExecution(
            entry=entry,
            record=record,
            done=asyncio.get_running_loop().create_future(),
            presenter=on_progress,
        )
        self._start(task_id, execution, "syncope-scan")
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
        context = catalog_context(self._catalog, entry)
        record = self._record(
            entry,
            task_id,
            TaskKind.CATALOG_SCAN,
            now,
            context,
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
            self.release(task_id)
            raise
        except Exception as exc:
            self.release(task_id)
            raise TaskJournalError(f"cannot create the task journal entry ({type(exc).__name__})") from exc
        execution = TaskExecution(
            entry=entry,
            record=record,
            done=asyncio.get_running_loop().create_future(),
            latest=CatalogTaskProgress(),
            presenter=on_progress,
        )
        self._start(task_id, execution, "syncope-catalog")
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
        context = playlist_context(self._playlists, entry)
        record = self._record(
            entry,
            task_id,
            TaskKind.PLAYLIST_SCAN,
            now,
            context,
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
            self.release(task_id)
            raise
        except Exception as exc:
            self.release(task_id)
            raise TaskJournalError(f"cannot create the task journal entry ({type(exc).__name__})") from exc
        execution = TaskExecution(
            entry=entry,
            record=record,
            done=asyncio.get_running_loop().create_future(),
            latest=PlaylistTaskProgress(),
            presenter=on_progress,
        )
        self._start(task_id, execution, "syncope-playlists")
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
        record = self._record(
            None,
            task_id,
            TaskKind.MATCHING,
            now,
            preparation.context,
            device_id=local_device_id,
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
            self.release(task_id)
            raise
        except Exception as exc:
            self.release(task_id)
            raise TaskJournalError(f"cannot create the task journal entry ({type(exc).__name__})") from exc
        execution = TaskExecution(
            record=record,
            done=asyncio.get_running_loop().create_future(),
            matching=preparation,
            latest=MatchingTaskProgress(),
            presenter=on_progress,
        )
        self._start(task_id, execution, "syncope-matching")
        return record

    async def preplan_full_sync(
        self,
        plan_id: str,
        left_device_id: DeviceId,
        right_device_id: DeviceId,
        build: Callable[[DeviceEntry, DeviceEntry], Awaitable[FullSyncPlan]],
    ) -> FullSyncPlan:
        """Reserve both devices and build the sealed plan without a task row."""
        async with self._submission_lock:
            if self._closing:
                raise ExecutorStateError("the task manager is shutting down")
            left = self.validate_scan(left_device_id)
            right = self.validate_scan(right_device_id)
            task_id = TaskId(plan_id)
            self._reserve((left_device_id, right_device_id), task_id)
            try:
                return await build(left, right)
            except BaseException:
                self.release(task_id)
                raise

    async def submit_full_sync(
        self,
        plan: FullSyncPlan,
        left_device_id: DeviceId,
        right_device_id: DeviceId,
        *,
        on_progress: ProgressPresenter | None = None,
    ) -> TaskRecord:
        """Persist a preplanned full sync and start its worker atomically."""
        async with self._submission_lock:
            return await self._submit_full_sync(
                plan,
                left_device_id,
                right_device_id,
                on_progress=on_progress,
            )

    async def _submit_full_sync(
        self,
        plan: FullSyncPlan,
        left_device_id: DeviceId,
        right_device_id: DeviceId,
        *,
        on_progress: ProgressPresenter | None,
    ) -> TaskRecord:
        from syncope.application.full_sync.ledger import planned_actions

        if type(plan) is not FullSyncPlan:
            raise InvalidTaskDataError("full sync submission requires a sealed FullSyncPlan")
        if plan.left_device_id != left_device_id or plan.right_device_id != right_device_id:
            raise InvalidTaskDataError("the sealed plan devices do not match the request")
        if self._closing:
            raise ExecutorStateError("the task manager is shutting down")
        task_id = TaskId(plan.plan_id)
        left = self.validate_scan(left_device_id, allowed_reservation=task_id)
        self.validate_scan(right_device_id, allowed_reservation=task_id)
        now = self._clock()
        self._reserve((left_device_id, right_device_id), task_id)
        context = FullSyncTaskContext(
            left_device_id=left_device_id,
            right_device_id=right_device_id,
            plan_id=plan.plan_id,
            catalog_plan_id=plan.catalog_plan.plan_id,
            playlist_plan_id=plan.playlist_plan.plan_id,
            topology=plan.topology.value,
            scope_policy=plan.scope_policy.value,
            slot=plan.catalog_plan.scope.slot,
            pair_id=plan.catalog_plan.scope.pair_id,
            playlist_pair_id=plan.playlist_plan.requested_pair_id,
        )
        record = self._record(
            left,
            task_id,
            TaskKind.FULL_SYNC,
            now,
            context,
            device_id=left_device_id,
        )
        try:
            async with self._uow_factory() as uow:
                await uow.tasks.create(
                    record,
                    TaskEventDraft(
                        event_type=TaskEventType.CREATED,
                        timestamp=now,
                        payload={
                            "device_id": left_device_id.value,
                            "right_device_id": right_device_id.value,
                            "kind": TaskKind.FULL_SYNC.value,
                            "plan_id": plan.plan_id,
                            "topology": plan.topology.value,
                        },
                    ),
                )
                await uow.sync.save(task_id, plan.catalog_plan)
                await uow.playlist_sync.save(task_id, plan.playlist_plan)
                if not await uow.sync.claim_for_full_sync(
                    plan.catalog_plan.plan_id,
                    task_id,
                    plan.catalog_plan.ledger_action_count,
                ):
                    raise TaskJournalError("the sealed catalog subplan cannot be claimed")
                if not await uow.playlist_sync.claim_for_full_sync(
                    plan.playlist_plan.plan_id,
                    task_id,
                    len(plan.playlist_plan.writes),
                ):
                    raise TaskJournalError("the sealed playlist subplan cannot be claimed")
                await uow.full_sync.create(task_id, plan)
                await uow.commit()
        except asyncio.CancelledError:
            self.release(task_id)
            raise
        except Exception as exc:
            self.release(task_id)
            raise TaskJournalError(f"cannot create the full-sync journal entry ({type(exc).__name__}: {exc})") from exc
        execution = TaskExecution(
            entry=left,
            record=record,
            done=asyncio.get_running_loop().create_future(),
            latest=FullSyncTaskProgress(actions_total=len(planned_actions(plan))),
            presenter=on_progress,
        )
        self._start(task_id, execution, "syncope-full-sync")
        return record

    def release(self, task_id: TaskId) -> None:
        """Release every reservation owned by a terminal task."""
        for device_id, owner in list(self._reservations.items()):
            if owner == task_id:
                del self._reservations[device_id]

    def reserve(self, device_ids: tuple[DeviceId, ...], task_id: TaskId) -> None:
        """Reserve device ids under the submission lock before any pending row."""
        self._reserve(device_ids, task_id)

    def _reserve(self, device_ids: tuple[DeviceId, ...], task_id: TaskId) -> None:
        """Reserve both device ids under the submission lock before any pending row."""
        for device_id in device_ids:
            owner = self._reservations.get(device_id)
            if owner is not None and owner != task_id:
                raise DeviceBusyError(f"device {device_id.value!r} is reserved by another task")
        for device_id in device_ids:
            self._reservations[device_id] = task_id

    def _start(self, task_id: TaskId, execution: TaskExecution, name: str) -> None:
        self._executions[task_id] = execution
        execution.task = asyncio.create_task(self._runner.run(execution), name=f"{name}-{task_id.value}")
        logger.info(
            "task submitted id=%s kind=%s device=%s",
            task_id.value,
            execution.record.kind.value,
            execution.record.device_id.value,
        )

    @staticmethod
    def _record(
        entry: DeviceEntry | None,
        task_id: TaskId,
        kind: TaskKind,
        now: datetime,
        context: (
            TaskContext
            | CatalogTaskContext
            | PlaylistTaskContext
            | MatchingTaskContext
            | SyncTaskContext
            | PlaylistSyncTaskContext
            | FullSyncTaskContext
        ),
        *,
        device_id: DeviceId | None = None,
        payload_version: int | None = None,
    ) -> TaskRecord:
        selected_device = device_id if device_id is not None else entry.device_id if entry is not None else None
        if selected_device is None:
            raise ValueError("a task requires a device id")
        return TaskRecord(
            task_id=task_id,
            kind=kind,
            device_id=selected_device,
            state=TaskState.PENDING,
            version=1,
            created_at=now,
            updated_at=now,
            context=context,
            payload_version=kind.payload_version if payload_version is None else payload_version,
        )


__all__ = ["TaskSubmissionService"]
