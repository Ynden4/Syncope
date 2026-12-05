"""SQL ledger of durable full-sync runs (ADR-0033).

The run row references the sealed catalog and playlist subplans stored in
their existing ledgers, carries only the immutable deletion artifact, and
mirrors every action into `full_sync_actions`. The repository never commits.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from sqlalchemy import or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from syncope.application.dto.tasks import TaskId
from syncope.application.full_sync.codec import (
    FullSyncPlanError,
    decode_deletion_plan,
    encode_deletion_plan,
)
from syncope.application.full_sync.errors import FullSyncPlanInvalidError
from syncope.application.full_sync.ledger import planned_actions
from syncope.application.full_sync.models import (
    FullSyncActionKind,
    FullSyncActionState,
    FullSyncPhase,
    FullSyncPlan,
    full_sync_config_fingerprint,
)
from syncope.application.full_sync.ports import FullSyncActionRecord, StoredFullSyncRun
from syncope.db.errors import DatabaseMappingError, FullSyncRunError
from syncope.db.mappers.tasks import from_db_datetime, to_db_datetime
from syncope.db.models.full_sync import FullSyncActionRow, FullSyncRunRow
from syncope.db.repositories._integrity import raise_mapped
from syncope.db.repositories.playlist_sync import SqlPlaylistSyncRepository
from syncope.db.repositories.sync import SqlSyncPlanRepository
from syncope.domain.tracks.models import TrackId


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class SqlFullSyncRepository:
    """Persistence boundary; the caller owns commit/rollback."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, task_id: TaskId, plan: FullSyncPlan) -> None:
        """Store the deletion artifact and the deterministic initial action ledger."""
        if type(plan) is not FullSyncPlan:
            raise FullSyncPlanInvalidError("only a FullSyncPlan can be stored")
        existing = await self._session.get(FullSyncRunRow, task_id.value)
        if existing is not None:
            raise FullSyncRunError(f"a full-sync run already exists for task {task_id.value!r}")
        deletion_json = encode_deletion_plan(plan.deletion_plan)
        now = to_db_datetime(datetime.now(UTC))
        self._session.add(
            FullSyncRunRow(
                task_id=task_id.value,
                catalog_plan_id=plan.catalog_plan.plan_id,
                playlist_plan_id=plan.playlist_plan.plan_id,
                deletion_plan_json=deletion_json,
                deletion_plan_digest=_digest(deletion_json),
                payload_version=1,
                phase=FullSyncPhase.CATALOG_COPY.value,
                warnings_json="[]",
                complete=False,
                requires_new_plan=False,
                state="planned",
                error_code=None,
                created_at=to_db_datetime(plan.created_at),
                updated_at=now,
            )
        )
        try:
            await self._session.flush()
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="create full-sync run")
        for action in planned_actions(plan):
            self._session.add(
                FullSyncActionRow(
                    task_id=task_id.value,
                    action_index=action.index,
                    phase=action.phase.value,
                    kind=action.kind.value,
                    subplan_index=action.subplan_index,
                    state=FullSyncActionState.PENDING.value,
                    code=None,
                    observation=None,
                    device_id=action.device_id,
                    path=action.path,
                    target_track_id=None if action.track_id is None else action.track_id.value,
                    updated_at=now,
                )
            )
        try:
            await self._session.flush()
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="create full-sync run")

    async def get(self, task_id: TaskId) -> StoredFullSyncRun | None:
        """Load the run, its sealed subplans and its action ledger."""
        row = await self._session.get(FullSyncRunRow, task_id.value)
        if row is None:
            return None
        return await self._stored(row)

    async def get_by_plan(self, plan_id: str) -> StoredFullSyncRun | None:
        row = (
            await self._session.execute(
                select(FullSyncRunRow)
                .where(
                    or_(
                        FullSyncRunRow.task_id == plan_id,
                        FullSyncRunRow.catalog_plan_id == plan_id,
                    )
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        return await self._stored(row)

    async def set_phase(self, task_id: TaskId, phase: FullSyncPhase) -> None:
        if not isinstance(phase, FullSyncPhase) or phase is FullSyncPhase.COMPLETE:
            raise FullSyncRunError("a running phase must be a non-terminal FullSyncPhase")
        result = await self._session.execute(
            update(FullSyncRunRow)
            .where(FullSyncRunRow.task_id == task_id.value)
            .values(state="running", phase=phase.value, updated_at=_now())
            .returning(FullSyncRunRow.task_id)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            raise FullSyncRunError(f"unknown full-sync run: {task_id.value}")
        await self._session.flush()

    async def set_run_state(self, task_id: TaskId, state: str, error_code: str | None = None) -> None:
        if state not in ("planned", "running", "succeeded", "failed", "cancelled", "interrupted"):
            raise FullSyncRunError(f"invalid full-sync run state: {state!r}")
        values: dict[str, object] = {
            "state": state,
            "error_code": error_code,
            "updated_at": _now(),
        }
        if state == "succeeded":
            values["phase"] = FullSyncPhase.COMPLETE.value
            values["complete"] = True
        elif state in ("failed", "interrupted", "cancelled"):
            values["requires_new_plan"] = True
        result = await self._session.execute(
            update(FullSyncRunRow)
            .where(FullSyncRunRow.task_id == task_id.value)
            .values(**values)
            .returning(FullSyncRunRow.task_id)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            raise FullSyncRunError(f"unknown full-sync run: {task_id.value}")
        await self._session.flush()

    async def finish(
        self,
        task_id: TaskId,
        *,
        complete: bool,
        requires_new_plan: bool,
        warnings: tuple[str, ...],
        error_code: str | None = None,
    ) -> None:
        """Persist the terminal summary flags after the last action."""
        import json

        result = await self._session.execute(
            update(FullSyncRunRow)
            .where(FullSyncRunRow.task_id == task_id.value)
            .values(
                complete=complete,
                requires_new_plan=requires_new_plan,
                warnings_json=json.dumps(list(warnings), ensure_ascii=True, separators=(",", ":")),
                state="failed" if requires_new_plan else "succeeded",
                error_code=error_code,
                phase=FullSyncPhase.COMPLETE.value if not requires_new_plan else FullSyncRunRow.phase,
                updated_at=_now(),
            )
            .returning(FullSyncRunRow.task_id)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            raise FullSyncRunError(f"unknown full-sync run: {task_id.value}")
        await self._session.flush()

    async def mark_action(
        self,
        task_id: TaskId,
        index: int,
        state: FullSyncActionState,
        *,
        code: str | None = None,
        observation: str | None = None,
    ) -> None:
        if not isinstance(state, FullSyncActionState):
            raise FullSyncRunError("an action state must be a FullSyncActionState")
        result = await self._session.execute(
            update(FullSyncActionRow)
            .where(
                FullSyncActionRow.task_id == task_id.value,
                FullSyncActionRow.action_index == index,
            )
            .values(
                state=state.value,
                code=code,
                observation=observation,
                updated_at=_now(),
            )
            .returning(FullSyncActionRow.action_index)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            raise FullSyncRunError(f"unknown full-sync action: {task_id.value}/{index}")
        await self._session.flush()

    async def recover(self, task_id: TaskId, code: str) -> None:
        """Mark every running action uncertain and the run interrupted."""
        await self._session.execute(
            update(FullSyncActionRow)
            .where(
                FullSyncActionRow.task_id == task_id.value,
                FullSyncActionRow.state == FullSyncActionState.RUNNING.value,
            )
            .values(
                state=FullSyncActionState.UNCERTAIN.value,
                code=code,
                updated_at=_now(),
            )
            .execution_options(synchronize_session=False)
        )
        await self._session.execute(
            update(FullSyncRunRow)
            .where(FullSyncRunRow.task_id == task_id.value)
            .values(
                state="interrupted",
                requires_new_plan=True,
                error_code=code,
                updated_at=_now(),
            )
            .execution_options(synchronize_session=False)
        )
        await self._session.flush()

    async def _stored(self, row: FullSyncRunRow) -> StoredFullSyncRun:
        if row.payload_version != 1:
            raise DatabaseMappingError("stored full-sync run has an unsupported payload version")
        if _digest(row.deletion_plan_json) != row.deletion_plan_digest:
            raise DatabaseMappingError(f"stored full-sync deletion digest does not match: {row.task_id!r}")
        try:
            deletion_plan = decode_deletion_plan(row.deletion_plan_json)
        except FullSyncPlanError as exc:
            raise DatabaseMappingError(f"stored full-sync deletion plan is not decodable: {exc}") from exc
        catalog_repo = SqlSyncPlanRepository(self._session)
        playlist_repo = SqlPlaylistSyncRepository(self._session)
        catalog = await catalog_repo.get_for_apply(row.catalog_plan_id)
        playlist = await playlist_repo.get_for_apply(row.playlist_plan_id)
        if catalog is None or playlist is None:
            raise DatabaseMappingError("stored full-sync subplans are missing")
        if catalog.apply_task_id != TaskId(row.task_id) or playlist.apply_task_id != TaskId(row.task_id):
            raise DatabaseMappingError("stored full-sync subplans are not claimed by this task")
        deletion = deletion_plan
        plan = FullSyncPlan(
            plan_id=row.task_id,
            created_at=from_db_datetime(row.created_at),
            left_device_id=catalog.plan.left_device_id,
            right_device_id=catalog.plan.right_device_id,
            topology=catalog.plan.topology,
            scope_policy=deletion.scope_policy,
            catalog_plan=catalog.plan,
            playlist_plan=playlist.plan,
            deletion_plan=deletion,
            config_fingerprint=full_sync_config_fingerprint(
                catalog.plan.config_fingerprint,
                playlist.plan.config_fingerprint,
                deletion.config_fingerprint,
                deletion.scope_policy,
            ),
        )
        actions = await self._actions(row.task_id)
        expected = planned_actions(plan)
        observed = [(item.index, item.phase, item.kind, item.subplan_index, item.track_id) for item in actions]
        wanted = [(item.index, item.phase, item.kind, item.subplan_index, item.track_id) for item in expected]
        if observed != wanted:
            raise DatabaseMappingError("stored full-sync action ledger has an unexpected shape")
        try:
            phase = FullSyncPhase(row.phase)
        except ValueError as exc:
            raise DatabaseMappingError("stored full-sync run has an invalid phase") from exc
        return StoredFullSyncRun(
            task_id=TaskId(row.task_id),
            plan=plan,
            state=row.state,
            current_phase=phase,
            actions=actions,
            error_code=row.error_code,
            artifact_sha256=row.deletion_plan_digest,
        )

    async def _actions(self, task_id: str) -> tuple[FullSyncActionRecord, ...]:
        rows = (
            (
                await self._session.execute(
                    select(FullSyncActionRow)
                    .where(FullSyncActionRow.task_id == task_id)
                    .order_by(FullSyncActionRow.action_index)
                )
            )
            .scalars()
            .all()
        )
        records: list[FullSyncActionRecord] = []
        for row in rows:
            try:
                phase = FullSyncPhase(row.phase)
                kind = FullSyncActionKind(row.kind)
                state = FullSyncActionState(row.state)
            except ValueError as exc:
                raise DatabaseMappingError(f"full-sync action {row.action_index} has an invalid value") from exc
            records.append(
                FullSyncActionRecord(
                    index=row.action_index,
                    phase=phase,
                    kind=kind,
                    subplan_index=row.subplan_index,
                    state=state,
                    code=row.code,
                    observation=row.observation,
                    device_id=row.device_id,
                    path=row.path,
                    track_id=None if row.target_track_id is None else TrackId(row.target_track_id),
                )
            )
        return tuple(records)


def _now() -> datetime:
    return to_db_datetime(datetime.now(UTC))


__all__ = ["SqlFullSyncRepository"]
