"""SQL ledger for sealed playlist sync plans.

The repository never commits. Artifacts are stored as exact canonical codec
text; reads re-verify the digest, the embedded plan id and the planning task's
successful terminal state. Claim is a conditional `apply_task_id IS NULL`
update and never creates a second apply task.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import cast

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from syncope.application.dto.tasks import TaskId, TaskKind, TaskState
from syncope.application.playlists.sync.codec import (
    decode_discovery_proposal,
    decode_plan,
    encode_discovery_proposal,
    encode_plan,
)
from syncope.application.playlists.sync.discovery import DiscoveryReport, DiscoveryReportInvalidError
from syncope.application.playlists.sync.models import (
    DuplicateEvidence,
    FrozenPlaylistPlan,
    PlaylistPlanInvalidError,
    PlaylistPlanLimitError,
    PlaylistPlanStaleError,
    PlaylistSyncDuplicateRecord,
    PlaylistSyncGuardRecord,
    PlaylistSyncIssueRecord,
    PlaylistSyncObservation,
    PlaylistSyncStepRecord,
    PlaylistSyncStepState,
    PlaylistWrite,
    StoredPlaylistSyncPlan,
)
from syncope.db.models.playlist_sync import (
    PlaylistScanReportRow,
    PlaylistSyncAudioGuardRow,
    PlaylistSyncDuplicateRow,
    PlaylistSyncIssueRow,
    PlaylistSyncPlanRow,
    PlaylistSyncStepRow,
)
from syncope.db.models.tasks import TaskJournalEventRow, TaskJournalRow
from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.sync.models import FileEvidence
from syncope.domain.tracks.models import TrackId


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


MAX_BACKUP_BYTES = 4 * 1024 * 1024
MAX_PLAN_BACKUP_BYTES = 64 * 1024 * 1024


def _ordered_writes(plan: FrozenPlaylistPlan) -> tuple[PlaylistWrite, ...]:
    return tuple(sorted(plan.writes, key=lambda write: (write.pair_id, write.target.location.device_id.value)))


class SqlPlaylistSyncRepository:
    """Persistence boundary over the unit-of-work session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def save(self, plan_task_id: TaskId, plan: FrozenPlaylistPlan) -> None:
        """Store exact canonical bytes, pending steps, guards, duplicates and issues; no commit."""
        artifact = encode_plan(plan)
        existing = await self._session.get(PlaylistSyncPlanRow, plan.plan_id)
        if existing is not None:
            raise PlaylistPlanStaleError(f"playlist sync plan already exists: {plan.plan_id}")
        self._session.add(
            PlaylistSyncPlanRow(
                plan_id=plan.plan_id,
                plan_task_id=plan_task_id.value,
                artifact=artifact,
                artifact_sha256=_digest(artifact.encode("utf-8")),
                apply_task_id=None,
            )
        )
        writes = _ordered_writes(plan)
        for index, _write in enumerate(writes):
            self._session.add(
                PlaylistSyncStepRow(
                    plan_id=plan.plan_id,
                    action_index=index,
                    state=PlaylistSyncStepState.PENDING.value,
                    code=None,
                    backup=None,
                    backup_sha256=None,
                    observation=None,
                )
            )

        await self._session.flush()
        pair_by_id = {pair.pair_id: pair for pair in plan.pairs}
        seen_guards: set[tuple[str, str]] = set()
        guard_index = 0
        for write in writes:
            pair = pair_by_id.get(write.pair_id)
            if pair is None:
                raise PlaylistPlanInvalidError(f"write references an unknown pair: {write.pair_id!r}")
            for guard in pair.audio_guards:
                fact = guard.fact
                key = (fact.location.device_id.value, location_keys(fact.location).path_key)
                if key in seen_guards:
                    continue
                seen_guards.add(key)
                self._session.add(
                    PlaylistSyncAudioGuardRow(
                        plan_id=plan.plan_id,
                        action_index=guard_index,
                        device_id=fact.location.device_id.value,
                        path=fact.location.raw_path,
                        physical_key=key[1],
                        size=fact.size,
                        modified_at=fact.modified_at,
                        sha256=fact.sha256,
                        track_id=guard.track_id.value,
                    )
                )
                guard_index += 1

        seen_duplicates: set[tuple[str, int, int]] = set()
        for pair in plan.pairs:
            for duplicate in pair.duplicates:
                if duplicate.device_id is None:
                    raise PlaylistPlanInvalidError("a stored duplicate requires a device id")
                duplicate_key = (
                    duplicate.device_id.value,
                    duplicate.kept_position,
                    duplicate.duplicate_position,
                )
                if duplicate_key in seen_duplicates:
                    continue
                seen_duplicates.add(duplicate_key)
                self._session.add(
                    PlaylistSyncDuplicateRow(
                        plan_id=plan.plan_id,
                        device_id=duplicate.device_id.value,
                        kept_position=duplicate.kept_position,
                        duplicate_position=duplicate.duplicate_position,
                        evidence=duplicate.evidence,
                        removed=duplicate.removed,
                    )
                )

        seen_issues: dict[tuple[str, str, int], bool] = {}
        for pair in plan.pairs:
            for issue in pair.issues:
                issue_key = (
                    issue.code,
                    "" if issue.device_id is None else issue.device_id.value,
                    issue.line or 0,
                )
                seen_issues[issue_key] = seen_issues.get(issue_key, False) or issue.blocking
        for (code, device_id, line), blocking in seen_issues.items():
            self._session.add(
                PlaylistSyncIssueRow(
                    plan_id=plan.plan_id,
                    code=code,
                    device_id=device_id if device_id else None,
                    line=line if line else None,
                    blocking=blocking,
                )
            )
        await self._session.flush()

    async def save_discovery_report(self, task_id: TaskId, report: DiscoveryReport) -> None:
        """Store canonical proposal JSON rows for one successful discovery task."""
        if type(report) is not DiscoveryReport:
            raise DiscoveryReportInvalidError("only a DiscoveryReport can be persisted")
        await self._session.execute(delete(PlaylistScanReportRow).where(PlaylistScanReportRow.task_id == task_id.value))
        for proposal in report.proposals:
            artifact = encode_discovery_proposal(proposal)
            self._session.add(
                PlaylistScanReportRow(
                    task_id=task_id.value,
                    proposal_json=artifact,
                    score_bps=proposal.score_bps,
                    matched_by=proposal.matched_by,
                    status=proposal.status,
                )
            )
        await self._session.flush()

    async def get_discovery_report(self, task_id: TaskId) -> DiscoveryReport | None:
        """Read one successful discovery report and verify every stored row."""
        task = await self._session.get(TaskJournalRow, task_id.value)
        if task is None or task.kind != TaskKind.PLAYLIST_DISCOVER.value:
            return None
        if task.state != TaskState.SUCCEEDED.value:
            return None
        rows = (
            (
                await self._session.execute(
                    select(PlaylistScanReportRow)
                    .where(PlaylistScanReportRow.task_id == task_id.value)
                    .order_by(PlaylistScanReportRow.score_bps.desc(), PlaylistScanReportRow.proposal_json)
                )
            )
            .scalars()
            .all()
        )
        proposals = []
        for row in rows:
            try:
                proposal = decode_discovery_proposal(row.proposal_json)
            except DiscoveryReportInvalidError as exc:
                raise DiscoveryReportInvalidError(f"stored discovery proposal is invalid: {exc}") from exc
            if (
                proposal.score_bps != row.score_bps
                or proposal.matched_by != row.matched_by
                or proposal.status != row.status
            ):
                raise DiscoveryReportInvalidError("stored discovery proposal metadata does not match its payload")
            proposals.append(proposal)
        save = bool(task.context.get("save", False))
        summary = task.summary if isinstance(task.summary, dict) else {}
        event_payload = (
            await self._session.execute(
                select(TaskJournalEventRow.payload)
                .where(
                    TaskJournalEventRow.task_id == task_id.value,
                    TaskJournalEventRow.event_type == "succeeded",
                )
                .order_by(TaskJournalEventRow.sequence.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if not isinstance(event_payload, dict):
            event_payload = {}
        complete = event_payload.get("complete", summary.get("complete", True))
        if type(complete) is not bool:
            raise DiscoveryReportInvalidError("stored discovery summary has an invalid complete flag")
        saved = event_payload.get("saved")
        if type(saved) is int and saved >= 0:
            saved_count = saved
        else:
            saved_count = sum(1 for proposal in proposals if proposal.status == "eligible") if save else 0
        return DiscoveryReport(
            proposals=tuple(proposals),
            saved_count=saved_count,
            complete=complete,
        )

    async def get(self, plan_id: str) -> StoredPlaylistSyncPlan | None:
        """Decode a usable plan; corrupt artifacts and non-successful planning refuse."""
        row = await self._session.get(PlaylistSyncPlanRow, plan_id)
        if row is None:
            return None
        plan_task = await self._session.get(TaskJournalRow, row.plan_task_id)
        if plan_task is None or plan_task.state != TaskState.SUCCEEDED.value:
            return None
        if _digest(row.artifact.encode("utf-8")) != row.artifact_sha256:
            raise PlaylistPlanInvalidError(f"stored playlist sync plan digest does not match: {plan_id}")
        try:
            plan = decode_plan(row.artifact, expected_plan_id=row.plan_id)
        except (PlaylistPlanInvalidError, PlaylistPlanLimitError) as exc:
            raise PlaylistPlanInvalidError(f"stored playlist sync plan is not decodable: {exc}") from exc
        return StoredPlaylistSyncPlan(
            plan_task_id=TaskId(row.plan_task_id),
            apply_task_id=None if row.apply_task_id is None else TaskId(row.apply_task_id),
            plan=plan,
        )

    async def get_by_apply_task(self, apply_task_id: TaskId) -> StoredPlaylistSyncPlan | None:
        plan_id = (
            await self._session.execute(
                select(PlaylistSyncPlanRow.plan_id).where(PlaylistSyncPlanRow.apply_task_id == apply_task_id.value)
            )
        ).scalar_one_or_none()
        return None if plan_id is None else await self.get(plan_id)

    async def claim(self, plan_id: str, apply_task_id: TaskId, action_count: int | None = None) -> bool:
        """Conditionally bind one apply task and ensure initial pending steps."""
        row = await self._session.get(PlaylistSyncPlanRow, plan_id)
        if row is None or row.apply_task_id is not None:
            return False
        stored = await self.get(plan_id)
        if stored is None:
            return False
        expected_actions = len(stored.plan.writes) if action_count is None else action_count
        if len(stored.plan.writes) != expected_actions:
            raise PlaylistPlanInvalidError("claim action count does not match the sealed plan")
        action_count = expected_actions
        result = await self._session.execute(
            update(PlaylistSyncPlanRow)
            .where(PlaylistSyncPlanRow.plan_id == plan_id, PlaylistSyncPlanRow.apply_task_id.is_(None))
            .values(apply_task_id=apply_task_id.value)
            .returning(PlaylistSyncPlanRow.plan_id)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            return False
        rows = list(
            (
                await self._session.execute(
                    select(PlaylistSyncStepRow)
                    .where(PlaylistSyncStepRow.plan_id == plan_id)
                    .order_by(PlaylistSyncStepRow.action_index)
                )
            ).scalars()
        )
        indices = [step.action_index for step in rows]
        if indices and indices != list(range(action_count)):
            raise PlaylistPlanInvalidError("stored playlist sync step ledger has an unexpected shape")
        existing = set(indices)
        for index in range(action_count):
            if index not in existing:
                self._session.add(
                    PlaylistSyncStepRow(
                        plan_id=plan_id,
                        action_index=index,
                        state=PlaylistSyncStepState.PENDING.value,
                        code=None,
                        backup=None,
                        backup_sha256=None,
                        observation=None,
                    )
                )
        await self._session.flush()
        return True

    async def start(self, plan_id: str, index: int, original: bytes, digest: str) -> None:
        """CAS pending->running while persisting the exact original backup."""
        if not isinstance(original, bytes) or not original:
            raise PlaylistPlanInvalidError("playlist backup must be non-empty bytes")
        if len(original) > MAX_BACKUP_BYTES:
            raise PlaylistPlanLimitError("playlist backup exceeds the per-action limit")
        if _digest(original) != digest or not isinstance(digest, str) or len(digest) != 64:
            raise PlaylistPlanInvalidError("playlist backup digest does not match its bytes")
        used = (
            await self._session.execute(
                select(func.coalesce(func.sum(func.length(PlaylistSyncStepRow.backup)), 0)).where(
                    PlaylistSyncStepRow.plan_id == plan_id
                )
            )
        ).scalar_one()
        if int(used) + len(original) > MAX_PLAN_BACKUP_BYTES:
            raise PlaylistPlanLimitError("playlist backups exceed the per-plan limit")
        result = await self._session.execute(
            update(PlaylistSyncStepRow)
            .where(
                PlaylistSyncStepRow.plan_id == plan_id,
                PlaylistSyncStepRow.action_index == index,
                PlaylistSyncStepRow.state == PlaylistSyncStepState.PENDING.value,
            )
            .values(
                state=PlaylistSyncStepState.RUNNING.value,
                backup=original,
                backup_sha256=digest,
            )
            .returning(PlaylistSyncStepRow.action_index)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            raise PlaylistPlanStaleError(f"playlist sync step {index} is not pending")
        await self._session.flush()

    async def finish(
        self,
        plan_id: str,
        index: int,
        state: PlaylistSyncStepState,
        code: str | None,
    ) -> None:
        """CAS running->terminal; a terminal step is never replayed."""
        if state is PlaylistSyncStepState.PENDING:
            if code is None:
                raise PlaylistPlanInvalidError("a pending block requires a diagnostic code")
            result = await self._session.execute(
                update(PlaylistSyncStepRow)
                .where(
                    PlaylistSyncStepRow.plan_id == plan_id,
                    PlaylistSyncStepRow.action_index == index,
                    PlaylistSyncStepRow.state == PlaylistSyncStepState.PENDING.value,
                )
                .values(code=code)
                .returning(PlaylistSyncStepRow.action_index)
                .execution_options(synchronize_session=False)
            )
            if result.scalar_one_or_none() is None:
                raise PlaylistPlanStaleError(f"playlist sync step {index} is not pending")
            await self._session.flush()
            return
        if state not in (
            PlaylistSyncStepState.DONE,
            PlaylistSyncStepState.FAILED,
            PlaylistSyncStepState.UNCERTAIN,
        ):
            raise PlaylistPlanInvalidError("finish requires a terminal playlist sync state")
        allowed = [PlaylistSyncStepState.RUNNING.value]
        if state is PlaylistSyncStepState.FAILED:
            allowed.append(PlaylistSyncStepState.PENDING.value)
        result = await self._session.execute(
            update(PlaylistSyncStepRow)
            .where(
                PlaylistSyncStepRow.plan_id == plan_id,
                PlaylistSyncStepRow.action_index == index,
                PlaylistSyncStepRow.state.in_(allowed),
            )
            .values(state=state.value, code=code)
            .returning(PlaylistSyncStepRow.action_index)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            raise PlaylistPlanStaleError(f"playlist sync step {index} is not running")
        await self._session.flush()

    async def get_backup(self, plan_id: str, index: int) -> bytes | None:
        """Return a backup only after re-verifying its stored digest."""
        row = (
            await self._session.execute(
                select(PlaylistSyncStepRow).where(
                    PlaylistSyncStepRow.plan_id == plan_id,
                    PlaylistSyncStepRow.action_index == index,
                )
            )
        ).scalar_one_or_none()
        if row is None or row.backup is None:
            return None
        if row.backup_sha256 is None or _digest(row.backup) != row.backup_sha256:
            raise PlaylistPlanInvalidError("stored playlist backup digest does not match")
        return bytes(row.backup)

    async def transition_step(
        self,
        plan_id: str,
        index: int,
        expected: PlaylistSyncStepState,
        updated: PlaylistSyncStepState,
        code: str | None = None,
    ) -> None:
        """Compare-and-set one step state; no implicit commit."""
        if type(index) is not int or index < 0:
            raise PlaylistPlanInvalidError("playlist sync step index must be a non-negative integer")
        if not isinstance(expected, PlaylistSyncStepState) or not isinstance(updated, PlaylistSyncStepState):
            raise PlaylistPlanInvalidError("playlist sync step transitions require state values")
        result = await self._session.execute(
            update(PlaylistSyncStepRow)
            .where(
                PlaylistSyncStepRow.plan_id == plan_id,
                PlaylistSyncStepRow.action_index == index,
                PlaylistSyncStepRow.state == expected.value,
            )
            .values(state=updated.value, code=code)
            .returning(PlaylistSyncStepRow.action_index)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            raise PlaylistPlanStaleError(f"playlist sync step {index} of {plan_id} no longer matches {expected.value}")
        await self._session.flush()

    async def list_steps(self, plan_id: str) -> tuple[PlaylistSyncStepRecord, ...]:
        rows = (
            (
                await self._session.execute(
                    select(PlaylistSyncStepRow)
                    .where(PlaylistSyncStepRow.plan_id == plan_id)
                    .order_by(PlaylistSyncStepRow.action_index)
                )
            )
            .scalars()
            .all()
        )
        records: list[PlaylistSyncStepRecord] = []
        for row in rows:
            try:
                state = PlaylistSyncStepState(row.state)
                observation = None if row.observation is None else PlaylistSyncObservation(row.observation)
            except ValueError as exc:
                raise PlaylistPlanInvalidError(
                    f"stored playlist sync step {row.action_index} has an invalid value"
                ) from exc
            records.append(
                PlaylistSyncStepRecord(
                    action_index=row.action_index,
                    state=state,
                    code=row.code,
                    observation=observation,
                    backup_sha256=row.backup_sha256,
                )
            )
        return tuple(records)

    async def steps(self, plan_id: str) -> tuple[PlaylistSyncStepRecord, ...]:
        """Plan-compatible alias for `list_steps`."""
        return await self.list_steps(plan_id)

    async def observe(
        self,
        plan_id: str,
        index: int,
        observation: PlaylistSyncObservation,
    ) -> None:
        """Plan-compatible alias for `record_observation`."""
        await self.record_observation(plan_id, index, observation)

    async def record_observation(
        self,
        plan_id: str,
        index: int,
        observation: PlaylistSyncObservation,
    ) -> None:
        if not isinstance(observation, PlaylistSyncObservation):
            raise PlaylistPlanInvalidError("observation must be a PlaylistSyncObservation")
        result = await self._session.execute(
            update(PlaylistSyncStepRow)
            .where(PlaylistSyncStepRow.plan_id == plan_id, PlaylistSyncStepRow.action_index == index)
            .values(observation=observation.value)
            .returning(PlaylistSyncStepRow.action_index)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            raise PlaylistPlanInvalidError(f"unknown playlist sync plan step: {plan_id}/{index}")
        await self._session.flush()

    async def list_audio_guards(self, plan_id: str) -> tuple[PlaylistSyncGuardRecord, ...]:
        rows = (
            (
                await self._session.execute(
                    select(PlaylistSyncAudioGuardRow)
                    .where(PlaylistSyncAudioGuardRow.plan_id == plan_id)
                    .order_by(
                        PlaylistSyncAudioGuardRow.action_index,
                        PlaylistSyncAudioGuardRow.device_id,
                        PlaylistSyncAudioGuardRow.physical_key,
                    )
                )
            )
            .scalars()
            .all()
        )
        records: list[PlaylistSyncGuardRecord] = []
        for row in rows:
            try:
                fact = FileEvidence(
                    location=DeviceLocation(device_id=DeviceId(row.device_id), raw_path=row.path),
                    size=row.size,
                    modified_at=_as_utc(row.modified_at),
                    sha256=row.sha256,
                )
                records.append(
                    PlaylistSyncGuardRecord(
                        action_index=row.action_index,
                        fact=fact,
                        track_id=TrackId(row.track_id),
                    )
                )
            except Exception as exc:
                raise PlaylistPlanInvalidError(
                    f"stored playlist sync guard {row.action_index} is invalid: {exc}"
                ) from exc
        return tuple(records)

    async def list_duplicates(self, plan_id: str) -> tuple[PlaylistSyncDuplicateRecord, ...]:
        rows = (
            (
                await self._session.execute(
                    select(PlaylistSyncDuplicateRow)
                    .where(PlaylistSyncDuplicateRow.plan_id == plan_id)
                    .order_by(
                        PlaylistSyncDuplicateRow.device_id,
                        PlaylistSyncDuplicateRow.duplicate_position,
                    )
                )
            )
            .scalars()
            .all()
        )
        records: list[PlaylistSyncDuplicateRecord] = []
        for row in rows:
            if row.evidence not in ("same_path", "full_sha256"):
                raise PlaylistPlanInvalidError("stored playlist sync duplicate has invalid evidence")
            evidence = cast(DuplicateEvidence, row.evidence)
            records.append(
                PlaylistSyncDuplicateRecord(
                    device_id=DeviceId(row.device_id),
                    kept_position=row.kept_position,
                    duplicate_position=row.duplicate_position,
                    evidence=evidence,
                    removed=row.removed,
                )
            )
        return tuple(records)

    async def list_issues(self, plan_id: str) -> tuple[PlaylistSyncIssueRecord, ...]:
        rows = (
            (
                await self._session.execute(
                    select(PlaylistSyncIssueRow)
                    .where(PlaylistSyncIssueRow.plan_id == plan_id)
                    .order_by(
                        PlaylistSyncIssueRow.code,
                        PlaylistSyncIssueRow.device_id,
                        PlaylistSyncIssueRow.line,
                    )
                )
            )
            .scalars()
            .all()
        )
        return tuple(
            PlaylistSyncIssueRecord(
                code=row.code,
                device_id=None if row.device_id is None else DeviceId(row.device_id),
                line=row.line,
                blocking=row.blocking,
            )
            for row in rows
        )

    async def recover_apply(self, apply_task_id: TaskId, code: str) -> None:
        """Mark every running step of one lost apply task uncertain; no I/O."""
        plan_ids = select(PlaylistSyncPlanRow.plan_id).where(PlaylistSyncPlanRow.apply_task_id == apply_task_id.value)
        await self._session.execute(
            update(PlaylistSyncStepRow)
            .where(
                PlaylistSyncStepRow.plan_id.in_(plan_ids),
                PlaylistSyncStepRow.state == PlaylistSyncStepState.RUNNING.value,
            )
            .values(state=PlaylistSyncStepState.UNCERTAIN.value, code=code)
            .execution_options(synchronize_session=False)
        )
        await self._session.flush()

    async def clear(self, plan_id: str) -> None:
        """Delete one plan and all of its ledger rows; no commit."""
        for table in (
            PlaylistSyncAudioGuardRow,
            PlaylistSyncDuplicateRow,
            PlaylistSyncIssueRow,
            PlaylistSyncStepRow,
        ):
            await self._session.execute(delete(table).where(table.plan_id == plan_id))
        await self._session.execute(delete(PlaylistSyncPlanRow).where(PlaylistSyncPlanRow.plan_id == plan_id))
        await self._session.flush()


__all__ = ["SqlPlaylistSyncRepository"]
