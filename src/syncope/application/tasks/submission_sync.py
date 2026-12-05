"""Serialized submission of every task kind and device reservations."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

from syncope.application.catalog_sync.ports import (
    StoredSyncPlan,
    SyncDeletePreparationProtocol,
    SyncTaskExecutorProtocol,
)
from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.tasks import (
    PLAYLIST_SYNC_PAYLOAD_VERSION,
    SYNC_PAYLOAD_VERSION,
    PlaylistSyncTaskProgress,
    SyncTaskContext,
    SyncTaskProgress,
    TaskEventDraft,
    TaskEventType,
    TaskId,
    TaskKind,
    TaskRecord,
)
from syncope.application.errors import (
    ExecutorStateError,
    InvalidRequestError,
    SyncPlanConsumedError,
    SyncPlanNotFoundError,
    SyncPlanStorageError,
)
from syncope.application.playlists.sync.models import (
    PlaylistSyncPlanConsumedError,
    PlaylistSyncPlanNotFoundError,
)
from syncope.application.playlists.sync.ports import (
    PlaylistSyncInspectOutcome,
    PlaylistSyncTaskExecutorProtocol,
)
from syncope.application.tasks.contexts import (
    playlist_discovery_context,
    playlist_sync_apply_context,
    playlist_sync_plan_context,
    sync_apply_context,
)
from syncope.application.tasks.execution import (
    PlaylistSyncPresenter,
    ProgressPresenter,
    TaskExecution,
)
from syncope.application.tasks.ports import Clock, TaskIdFactory, TaskUnitOfWorkFactory
from syncope.domain.devices.models import DeviceId


class SyncTaskSubmissions:
    """Sync and playlist-sync submission methods mixed into the service."""

    _uow_factory: TaskUnitOfWorkFactory
    _sync: SyncTaskExecutorProtocol | None
    _playlist_sync: PlaylistSyncTaskExecutorProtocol | None
    _id_factory: TaskIdFactory
    _clock: Clock
    _submission_lock: asyncio.Lock
    _closing: bool

    def validate_scan(self, device_id: DeviceId) -> DeviceEntry:
        raise NotImplementedError

    def release(self, task_id: TaskId) -> None:
        raise NotImplementedError

    def _reserve(self, device_ids: tuple[DeviceId, ...], task_id: TaskId) -> None:
        raise NotImplementedError

    def _start(self, task_id: TaskId, execution: TaskExecution, name: str) -> None:
        raise NotImplementedError

    @staticmethod
    def _record(
        entry: DeviceEntry | None,
        task_id: TaskId,
        kind: TaskKind,
        now: Any,
        context: Any,
        *,
        device_id: DeviceId | None = None,
        payload_version: int | None = None,
    ) -> TaskRecord:
        raise NotImplementedError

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
        """Serialize reservation and durable planning submission."""
        async with self._submission_lock:
            return await self._submit_sync_plan(
                left,
                right,
                slot=slot,
                pair_id=pair_id,
                include_deletes=include_deletes,
                on_progress=on_progress,
            )

    async def _submit_sync_plan(
        self,
        left: DeviceId,
        right: DeviceId,
        *,
        slot: str | None,
        pair_id: str | None,
        include_deletes: bool,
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
            if include_deletes and not isinstance(self._sync, SyncDeletePreparationProtocol):
                raise InvalidRequestError("sync_delete_unsupported: this runtime cannot plan DELETE actions")
            if include_deletes:
                assert isinstance(self._sync, SyncDeletePreparationProtocol)
                context = await self._sync.prepare_with_deletes(
                    left_entry,
                    right_entry,
                    slot=slot,
                    pair_id=pair_id,
                    plan_id=plan_id,
                )
            else:
                context = await self._sync.prepare(
                    left_entry,
                    right_entry,
                    slot=slot,
                    pair_id=pair_id,
                    plan_id=plan_id,
                )
            if not isinstance(context, SyncTaskContext):
                raise ExecutorStateError("sync preparation returned an invalid context")
            context = context_with_plan_id(context, plan_id)
            now = self._clock()
            record = self._record(
                left_entry,
                task_id,
                TaskKind.CATALOG_SYNC_PLAN,
                now,
                context,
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
                            "kind": TaskKind.CATALOG_SYNC_PLAN.value,
                            "plan_id": plan_id,
                        },
                    ),
                )
                await uow.commit()
        except BaseException:
            self.release(task_id)
            raise
        execution = TaskExecution(
            entry=left_entry,
            record=record,
            done=asyncio.get_running_loop().create_future(),
            latest=SyncTaskProgress(),
            presenter=on_progress,
            sync_entries=(left_entry, right_entry),
            plan_id=plan_id,
        )
        self._start(task_id, execution, "syncope-sync-plan")
        return record

    async def submit_sync_apply(
        self,
        plan_id: str,
        *,
        confirm_deletes: bool = False,
        on_progress: ProgressPresenter | None = None,
    ) -> TaskRecord:
        """Claim a sealed plan and create one pending apply task atomically."""
        async with self._submission_lock:
            return await self._submit_sync_apply(plan_id, confirm_deletes=confirm_deletes, on_progress=on_progress)

    async def _submit_sync_apply(
        self,
        plan_id: str,
        *,
        confirm_deletes: bool,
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
        if plan.delete_actions and not confirm_deletes:
            raise InvalidRequestError(
                "sync_delete_confirmation_required: sync apply with DELETE actions requires --confirm-deletes"
            )
        if plan.blockers:
            raise SyncPlanStorageError("sync plan has global blockers")
        left_entry = self.validate_scan(plan.left_device_id)
        right_entry = self.validate_scan(plan.right_device_id)
        task_id = self._id_factory()
        self._reserve((plan.left_device_id, plan.right_device_id), task_id)
        context = sync_apply_context(plan)
        now = self._clock()
        record = self._record(
            left_entry,
            task_id,
            TaskKind.CATALOG_SYNC_APPLY,
            now,
            context,
            device_id=plan.left_device_id,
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
                            "kind": TaskKind.CATALOG_SYNC_APPLY.value,
                            "plan_id": plan.plan_id,
                        },
                    ),
                )
                claimed = await uow.sync.claim(plan.plan_id, task_id, stored.ledger_action_count)
                if not claimed:
                    raise SyncPlanConsumedError(f"sync plan is already claimed: {plan_id}")
                await uow.commit()
        except BaseException:
            self.release(task_id)
            raise
        execution = TaskExecution(
            entry=left_entry,
            record=record,
            done=asyncio.get_running_loop().create_future(),
            latest=SyncTaskProgress(actions_total=stored.ledger_action_count),
            presenter=on_progress,
            sync=stored_with_apply_task(stored, task_id),
            sync_entries=(left_entry, right_entry),
            plan_id=plan.plan_id,
        )
        self._start(task_id, execution, "syncope-sync-apply")
        return record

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
        async with self._submission_lock:
            if self._playlist_sync is None:
                raise ExecutorStateError("playlist discovery is unavailable in this runtime")
            if self._closing:
                raise ExecutorStateError("the task manager is shutting down")
            left_entry = self.validate_scan(left)
            right_entry = self.validate_scan(right)
            if left_entry.kind is right_entry.kind:
                raise InvalidRequestError("playlist discovery requires devices of opposite kinds")
            task_id = self._id_factory()
            self._reserve((left, right), task_id)
            now = self._clock()
            context = playlist_discovery_context(left, right, save=save)
            record = self._record(
                None,
                task_id,
                TaskKind.PLAYLIST_DISCOVER,
                now,
                context,
                device_id=left,
                payload_version=PLAYLIST_SYNC_PAYLOAD_VERSION,
            )
            try:
                async with self._uow_factory() as uow:
                    await uow.tasks.create(
                        record,
                        TaskEventDraft(
                            event_type=TaskEventType.CREATED,
                            timestamp=now,
                            payload={
                                "device_id": left.value,
                                "right_device_id": right.value,
                                "kind": TaskKind.PLAYLIST_DISCOVER.value,
                                "save": save,
                            },
                        ),
                    )
                    await uow.commit()
            except BaseException:
                self.release(task_id)
                raise
            execution = TaskExecution(
                record=record,
                done=asyncio.get_running_loop().create_future(),
                latest=PlaylistSyncTaskProgress(),
                presenter=on_progress,
                playlist_sync_entries=(left_entry, right_entry),
                playlist_save=save,
                playlist_accept_unverified=accept_unverified,
            )
            self._start(task_id, execution, "syncope-playlist-discover")
            return record

    async def submit_playlist_sync_plan(
        self,
        left: DeviceId,
        right: DeviceId,
        *,
        pair_id: str | None = None,
        on_progress: PlaylistSyncPresenter | None = None,
    ) -> TaskRecord:
        """Submit a durable playlist sync planning run."""
        async with self._submission_lock:
            if self._playlist_sync is None:
                raise ExecutorStateError("playlist sync planning is unavailable in this runtime")
            if self._closing:
                raise ExecutorStateError("the task manager is shutting down")
            left_entry = self.validate_scan(left)
            right_entry = self.validate_scan(right)
            preparation = await self._playlist_sync.prepare(left_entry, right_entry, pair_id)
            task_id = self._id_factory()
            self._reserve((left, right), task_id)
            now = self._clock()
            context = playlist_sync_plan_context(left, right, pair_id=pair_id)
            record = self._record(
                None,
                task_id,
                TaskKind.PLAYLIST_SYNC_PLAN,
                now,
                context,
                device_id=left,
                payload_version=PLAYLIST_SYNC_PAYLOAD_VERSION,
            )
            try:
                async with self._uow_factory() as uow:
                    await uow.tasks.create(
                        record,
                        TaskEventDraft(
                            event_type=TaskEventType.CREATED,
                            timestamp=now,
                            payload={
                                "device_id": left.value,
                                "right_device_id": right.value,
                                "kind": TaskKind.PLAYLIST_SYNC_PLAN.value,
                                "pair_id": pair_id,
                            },
                        ),
                    )
                    await uow.commit()
            except BaseException:
                self.release(task_id)
                raise
            execution = TaskExecution(
                record=record,
                done=asyncio.get_running_loop().create_future(),
                latest=PlaylistSyncTaskProgress(),
                presenter=on_progress,
                playlist_sync_entries=(left_entry, right_entry),
                playlist_preparation=preparation,
            )
            self._start(task_id, execution, "syncope-playlist-plan")
            return record

    async def submit_playlist_sync_apply(
        self,
        plan_id: str,
        *,
        on_progress: PlaylistSyncPresenter | None = None,
    ) -> TaskRecord:
        """Claim a sealed playlist plan and create one pending apply task."""
        async with self._submission_lock:
            if self._playlist_sync is None:
                raise ExecutorStateError("playlist sync apply is unavailable in this runtime")
            if self._closing:
                raise ExecutorStateError("the task manager is shutting down")
            async with self._uow_factory() as uow:
                stored = await uow.playlist_sync.get(plan_id)
            if stored is None:
                raise PlaylistSyncPlanNotFoundError(f"unknown or unusable playlist sync plan: {plan_id}")
            if stored.apply_task_id is not None:
                raise PlaylistSyncPlanConsumedError(f"playlist sync plan is already claimed: {plan_id}")
            plan = stored.plan
            await self._playlist_sync.validate_apply(plan)
            left_entry = self.validate_scan(plan.left_device_id)
            right_entry = self.validate_scan(plan.right_device_id)
            task_id = self._id_factory()
            self._reserve((plan.left_device_id, plan.right_device_id), task_id)
            now = self._clock()
            context = playlist_sync_apply_context(plan)
            record = self._record(
                None,
                task_id,
                TaskKind.PLAYLIST_SYNC_APPLY,
                now,
                context,
                device_id=plan.left_device_id,
                payload_version=PLAYLIST_SYNC_PAYLOAD_VERSION,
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
                                "kind": TaskKind.PLAYLIST_SYNC_APPLY.value,
                                "plan_id": plan.plan_id,
                            },
                        ),
                    )
                    claimed = await uow.playlist_sync.claim(plan.plan_id, task_id, len(plan.writes))
                    if not claimed:
                        raise PlaylistSyncPlanConsumedError(f"playlist sync plan is already claimed: {plan_id}")
                    await uow.commit()
            except BaseException:
                self.release(task_id)
                raise
            execution = TaskExecution(
                record=record,
                done=asyncio.get_running_loop().create_future(),
                latest=PlaylistSyncTaskProgress(
                    pairs_total=len(plan.pairs),
                    writes_total=len(plan.writes),
                ),
                presenter=on_progress,
                playlist_sync_entries=(left_entry, right_entry),
                playlist_plan_id=plan.plan_id,
                playlist_plan=plan,
            )
            self._start(task_id, execution, "syncope-playlist-apply")
            return record

    async def inspect_playlist_sync(
        self,
        plan_id: str,
        *,
        backup_dir: Path | None = None,
    ) -> PlaylistSyncInspectOutcome:
        """Read-only inspection under both device reservations; no apply task."""
        async with self._submission_lock:
            if self._playlist_sync is None:
                raise ExecutorStateError("playlist sync inspect is unavailable in this runtime")
            if self._closing:
                raise ExecutorStateError("the task manager is shutting down")
            async with self._uow_factory() as uow:
                stored = await uow.playlist_sync.get(plan_id)
            if stored is None:
                raise PlaylistSyncPlanNotFoundError(f"unknown or unusable playlist sync plan: {plan_id}")
            plan = stored.plan
            left_entry = self.validate_scan(plan.left_device_id)
            right_entry = self.validate_scan(plan.right_device_id)
            reservation_id = self._id_factory()
            self._reserve((plan.left_device_id, plan.right_device_id), reservation_id)
            try:
                return await self._playlist_sync.inspect(
                    plan_id,
                    left_entry,
                    right_entry,
                    backup_dir=backup_dir,
                )
            finally:
                self.release(reservation_id)


def context_with_plan_id(context: SyncTaskContext, plan_id: str) -> SyncTaskContext:
    return replace(context, plan_id=plan_id)


def stored_with_apply_task(stored: StoredSyncPlan, task_id: TaskId) -> StoredSyncPlan:
    return replace(stored, apply_task_id=task_id)


__all__ = ["SyncTaskSubmissions"]
