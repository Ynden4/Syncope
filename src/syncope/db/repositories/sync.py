"""SQL ledger for sealed sync plans (ADR-0030).

The repository never commits. Artifacts are stored as the exact canonical codec
bytes; reads re-verify the digest, the embedded plan id and the planning task's
successful terminal state. Claim is a conditional `apply_task_id IS NULL`
update and never creates a second apply task.
"""

from __future__ import annotations

import hashlib

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from syncope.application.catalog_sync.codec import decode_plan, encode_plan
from syncope.application.catalog_sync.errors import InvalidSyncPlanError
from syncope.application.catalog_sync.ports import (
    StoredSyncPlan,
    SyncRecoveryObservation,
    SyncStepRecord,
    SyncStepState,
)
from syncope.application.dto.tasks import TaskId, TaskState
from syncope.application.errors import (
    InvalidTaskDataError,
    SyncPlanNotFoundError,
    SyncPlanStorageError,
    SyncStepTransitionError,
)
from syncope.db.models.tasks import SyncPlanRow, SyncStepRow, TaskJournalRow
from syncope.domain.sync.models import FrozenSyncPlan


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class SqlSyncPlanRepository:
    """Persistence boundary over the unit-of-work session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def save(self, plan_task_id: TaskId, plan: FrozenSyncPlan) -> None:
        """Store exact canonical bytes and initial pending steps; no commit."""
        artifact = encode_plan(plan)
        existing = await self._session.get(SyncPlanRow, plan.plan_id)
        if existing is not None:
            raise InvalidTaskDataError(f"sync plan already exists: {plan.plan_id}")
        self._session.add(
            SyncPlanRow(
                plan_id=plan.plan_id,
                plan_task_id=plan_task_id.value,
                artifact=artifact,
                artifact_sha256=_digest(artifact.encode("utf-8")),
                apply_task_id=None,
            )
        )
        for index in range(plan.ledger_action_count):
            self._session.add(
                SyncStepRow(
                    plan_id=plan.plan_id,
                    action_index=index,
                    state=SyncStepState.PENDING.value,
                    code=None,
                    observation=None,
                )
            )
        await self._session.flush()

    async def get(self, plan_id: str) -> StoredSyncPlan | None:
        """Decode a usable plan; corrupt artifacts and non-successful planning refuse."""
        return await self._load(plan_id, require_succeeded=True)

    async def get_for_apply(self, plan_id: str) -> StoredSyncPlan | None:
        """Load a subplan claimed by a full-sync task whose planning is not terminal yet."""
        return await self._load(plan_id, require_succeeded=False)

    async def _load(self, plan_id: str, *, require_succeeded: bool) -> StoredSyncPlan | None:
        row = await self._session.get(SyncPlanRow, plan_id)
        if row is None:
            return None
        if require_succeeded:
            plan_task = await self._session.get(TaskJournalRow, row.plan_task_id)
            if plan_task is None or plan_task.state != TaskState.SUCCEEDED.value:
                return None
        artifact = row.artifact
        if _digest(artifact.encode("utf-8")) != row.artifact_sha256:
            raise SyncPlanStorageError(f"stored sync plan digest does not match: {plan_id}")
        try:
            plan = decode_plan(artifact)
        except InvalidSyncPlanError as exc:
            raise SyncPlanStorageError(f"stored sync plan is not decodable: {exc}") from exc
        if plan.plan_id != row.plan_id:
            raise SyncPlanStorageError("stored sync plan id does not match the artifact")
        return StoredSyncPlan(
            plan_task_id=TaskId(row.plan_task_id),
            apply_task_id=None if row.apply_task_id is None else TaskId(row.apply_task_id),
            plan=plan,
        )

    async def claim(self, plan_id: str, apply_task_id: TaskId, action_count: int) -> bool:
        """Conditionally bind one apply task and ensure initial pending steps."""
        return await self._claim(plan_id, apply_task_id, action_count, require_succeeded=True)

    async def claim_for_full_sync(
        self,
        plan_id: str,
        apply_task_id: TaskId,
        action_count: int,
    ) -> bool:
        """Claim a subplan for the full-sync task that is still planning/running."""
        return await self._claim(plan_id, apply_task_id, action_count, require_succeeded=False)

    async def _claim(
        self,
        plan_id: str,
        apply_task_id: TaskId,
        action_count: int,
        *,
        require_succeeded: bool,
    ) -> bool:
        row = await self._session.get(SyncPlanRow, plan_id)
        if row is None:
            return False
        if row.apply_task_id is not None:
            return False
        stored = await self._load(plan_id, require_succeeded=require_succeeded)
        if stored is None:
            return False
        if stored.plan.ledger_action_count != action_count:
            raise InvalidTaskDataError("claim action count does not match the sealed plan")
        result = await self._session.execute(
            update(SyncPlanRow)
            .where(SyncPlanRow.plan_id == plan_id, SyncPlanRow.apply_task_id.is_(None))
            .values(apply_task_id=apply_task_id.value)
            .returning(SyncPlanRow.plan_id)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            return False
        rows = list(
            (
                await self._session.execute(
                    select(SyncStepRow).where(SyncStepRow.plan_id == plan_id).order_by(SyncStepRow.action_index)
                )
            ).scalars()
        )
        indices = [row.action_index for row in rows]
        if indices and indices != list(range(action_count)):
            raise SyncPlanStorageError("stored sync step ledger has an unexpected shape")
        existing = set(indices)
        for index in range(action_count):
            if index not in existing:
                self._session.add(
                    SyncStepRow(
                        plan_id=plan_id,
                        action_index=index,
                        state=SyncStepState.PENDING.value,
                        code=None,
                        observation=None,
                    )
                )
        await self._session.flush()
        return True

    async def transition_step(
        self,
        plan_id: str,
        index: int,
        expected: SyncStepState,
        updated: SyncStepState,
        code: str | None = None,
    ) -> None:
        """Compare-and-set one step state; no implicit commit."""
        if type(index) is not int or index < 0:
            raise InvalidTaskDataError("sync step index must be a non-negative integer")
        if not isinstance(expected, SyncStepState) or not isinstance(updated, SyncStepState):
            raise InvalidTaskDataError("sync step transitions require SyncStepState values")
        result = await self._session.execute(
            update(SyncStepRow)
            .where(
                SyncStepRow.plan_id == plan_id,
                SyncStepRow.action_index == index,
                SyncStepRow.state == expected.value,
            )
            .values(state=updated.value, code=code)
            .returning(SyncStepRow.action_index)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            raise SyncStepTransitionError(f"sync step {index} of {plan_id} no longer matches {expected.value}")
        await self._session.flush()

    async def list_steps(self, plan_id: str) -> tuple[SyncStepRecord, ...]:
        """Ordered durable step records; empty for an unknown plan."""
        rows = (
            (
                await self._session.execute(
                    select(SyncStepRow).where(SyncStepRow.plan_id == plan_id).order_by(SyncStepRow.action_index)
                )
            )
            .scalars()
            .all()
        )
        records: list[SyncStepRecord] = []
        for row in rows:
            try:
                state = SyncStepState(row.state)
                observation = None if row.observation is None else SyncRecoveryObservation(row.observation)
            except ValueError as exc:
                raise SyncPlanStorageError(f"stored sync step {row.action_index} has an invalid value") from exc
            records.append(
                SyncStepRecord(
                    action_index=row.action_index,
                    state=state,
                    code=row.code,
                    observation=observation,
                )
            )
        return tuple(records)

    async def record_observation(
        self,
        plan_id: str,
        index: int,
        observation: SyncRecoveryObservation,
    ) -> None:
        """Store the latest read-only inspection result without changing step state."""
        if not isinstance(observation, SyncRecoveryObservation):
            raise InvalidTaskDataError("observation must be a SyncRecoveryObservation")
        result = await self._session.execute(
            update(SyncStepRow)
            .where(SyncStepRow.plan_id == plan_id, SyncStepRow.action_index == index)
            .values(observation=observation.value)
            .returning(SyncStepRow.action_index)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            raise SyncPlanNotFoundError(f"unknown sync plan step: {plan_id}/{index}")
        await self._session.flush()

    async def recover_apply(self, apply_task_id: TaskId, code: str) -> None:
        """Mark every running step of one lost apply task uncertain; no I/O."""
        plan_ids = select(SyncPlanRow.plan_id).where(SyncPlanRow.apply_task_id == apply_task_id.value)
        await self._session.execute(
            update(SyncStepRow)
            .where(SyncStepRow.plan_id.in_(plan_ids), SyncStepRow.state == SyncStepState.RUNNING.value)
            .values(state=SyncStepState.UNCERTAIN.value, code=code)
            .execution_options(synchronize_session=False)
        )
        await self._session.flush()


__all__ = ["SqlSyncPlanRepository"]
