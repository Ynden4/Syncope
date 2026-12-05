"""Physical catalog deletion used by OmniDelete and DB-only commands.

The repository never commits. Track rows are hard-deleted, their locations are
removed by the existing foreign-key cascade, and playlist positions that point
at the deleted tracks are compacted in their original order. A playlist with no
remaining entries stays as an empty row.
"""

from __future__ import annotations

import hashlib
from typing import cast

from sqlalchemy import Table, delete, insert, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from syncope.application.deletion.codec import decode_deletion, encode_deletion
from syncope.application.deletion.errors import (
    DeletionArtifactError,
    DeletionPlanStorageError,
    DeletionStepTransitionError,
)
from syncope.application.deletion.models import (
    DeletionArtifact,
    DeletionStepRecord,
    DeletionStepState,
)
from syncope.db.models.deletion import DeletionPlanRow, DeletionStepRow
from syncope.db.models.playlists import PlaylistEntryRow
from syncope.db.models.tracks import TrackRow
from syncope.db.repositories._chunks import chunks
from syncope.db.repositories._integrity import raise_mapped
from syncope.domain.tracks.models import TrackId

_TRACKS = cast(Table, TrackRow.__table__)
_PLAYLIST_ENTRIES = cast(Table, PlaylistEntryRow.__table__)

_ALLOWED_TRANSITIONS: dict[DeletionStepState, frozenset[DeletionStepState]] = {
    DeletionStepState.PENDING: frozenset({DeletionStepState.RUNNING, DeletionStepState.FAILED}),
    DeletionStepState.RUNNING: frozenset(
        {DeletionStepState.DONE, DeletionStepState.FAILED, DeletionStepState.UNCERTAIN}
    ),
    DeletionStepState.FAILED: frozenset({DeletionStepState.RUNNING, DeletionStepState.DONE}),
    DeletionStepState.UNCERTAIN: frozenset({DeletionStepState.RUNNING, DeletionStepState.DONE}),
    DeletionStepState.DONE: frozenset(),
}


class SqlDeletionRepository:
    """Hard delete over the shared unit-of-work session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def save(self, artifact: DeletionArtifact) -> None:
        """Seal one artifact and its pending step ledger; never commits."""
        artifact_text = encode_deletion(artifact)
        digest = hashlib.sha256(artifact_text.encode("utf-8")).hexdigest()
        existing = await self._session.get(DeletionPlanRow, artifact.plan_id)
        if existing is not None:
            raise DeletionPlanStorageError(f"deletion plan already exists: {artifact.plan_id}")
        self._session.add(
            DeletionPlanRow(
                plan_id=artifact.plan_id,
                artifact=artifact_text,
                digest=digest,
                started=0,
            )
        )
        for step in artifact.steps():
            self._session.add(
                DeletionStepRow(
                    plan_id=artifact.plan_id,
                    step_index=step.index,
                    state=DeletionStepState.PENDING.value,
                    code=None,
                )
            )
        await self._session.flush()

    async def load(self, plan_id: str) -> DeletionArtifact | None:
        """Decode and verify one stored artifact, including its ledger shape."""
        row = await self._session.get(DeletionPlanRow, plan_id)
        if row is None:
            return None
        if hashlib.sha256(row.artifact.encode("utf-8")).hexdigest() != row.digest:
            raise DeletionPlanStorageError(f"stored deletion digest does not match: {plan_id}")
        try:
            artifact = decode_deletion(row.artifact)
        except DeletionArtifactError as exc:
            raise DeletionPlanStorageError(f"stored deletion plan is not decodable: {exc}") from exc
        if artifact.plan_id != row.plan_id:
            raise DeletionPlanStorageError("stored deletion plan id does not match the artifact")
        records = await self.list_steps(plan_id)
        expected_indices = list(range(len(artifact.steps())))
        if [record.step_index for record in records] != expected_indices:
            raise DeletionPlanStorageError("stored deletion step ledger has an unexpected shape")
        return artifact

    async def is_started(self, plan_id: str) -> bool:
        row = await self._session.get(DeletionPlanRow, plan_id)
        return bool(row is not None and row.started == 1)

    async def start(self, plan_id: str) -> bool:
        """CAS `started=0 -> 1`; returns False for a consumed or unknown plan."""
        result = await self._session.execute(
            update(DeletionPlanRow)
            .where(DeletionPlanRow.plan_id == plan_id, DeletionPlanRow.started == 0)
            .values(started=1)
            .returning(DeletionPlanRow.plan_id)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            return False
        await self._session.flush()
        return True

    async def transition(
        self,
        plan_id: str,
        index: int,
        expected: DeletionStepState,
        updated: DeletionStepState,
        code: str | None = None,
    ) -> None:
        """CAS one step state according to the public deletion transition set."""
        if type(index) is not int or index < 0:
            raise DeletionStepTransitionError("deletion step index must be a non-negative integer")
        if not isinstance(expected, DeletionStepState) or not isinstance(updated, DeletionStepState):
            raise DeletionStepTransitionError("deletion transitions require DeletionStepState values")
        if updated not in _ALLOWED_TRANSITIONS[expected]:
            raise DeletionStepTransitionError(f"deletion transition {expected.value} -> {updated.value} is not allowed")
        result = await self._session.execute(
            update(DeletionStepRow)
            .where(
                DeletionStepRow.plan_id == plan_id,
                DeletionStepRow.step_index == index,
                DeletionStepRow.state == expected.value,
            )
            .values(state=updated.value, code=code)
            .returning(DeletionStepRow.step_index)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            raise DeletionStepTransitionError(f"deletion step {index} of {plan_id} no longer matches {expected.value}")
        await self._session.flush()

    async def recover(self, plan_id: str, *, code: str = "executor_lost") -> int:
        """Turn leftover running steps of one plan into uncertain; no I/O."""
        if not isinstance(code, str) or not code:
            raise DeletionStepTransitionError("deletion recovery code must be non-empty")
        result = await self._session.execute(
            update(DeletionStepRow)
            .where(
                DeletionStepRow.plan_id == plan_id,
                DeletionStepRow.state == DeletionStepState.RUNNING.value,
            )
            .values(state=DeletionStepState.UNCERTAIN.value, code=code)
            .execution_options(synchronize_session=False)
        )
        await self._session.flush()
        return int(getattr(result, "rowcount", 0) or 0)

    async def list_steps(self, plan_id: str) -> tuple[DeletionStepRecord, ...]:
        """Ordered durable step records; empty for an unknown plan."""
        rows = (
            (
                await self._session.execute(
                    select(DeletionStepRow)
                    .where(DeletionStepRow.plan_id == plan_id)
                    .order_by(DeletionStepRow.step_index.asc())
                )
            )
            .scalars()
            .all()
        )
        records: list[DeletionStepRecord] = []
        for row in rows:
            try:
                state = DeletionStepState(row.state)
            except ValueError as exc:
                raise DeletionPlanStorageError(f"stored deletion step {row.step_index} has an invalid state") from exc
            records.append(
                DeletionStepRecord(
                    step_index=row.step_index,
                    state=state,
                    code=row.code,
                )
            )
        return tuple(records)

    async def hard_delete_tracks(self, track_ids: tuple[TrackId, ...]) -> int:
        """Delete track rows and compact every playlist they were part of."""
        identities = tuple(dict.fromkeys(track_id.value for track_id in track_ids))
        if not identities:
            return 0
        try:
            await self._session.flush()
            existing: set[str] = set()
            for chunk in chunks(identities):
                result = await self._session.execute(
                    select(TrackRow.track_id).where(TrackRow.track_id.in_(list(chunk)))
                )
                existing.update(result.scalars().all())
            if not existing:
                return 0

            playlist_pks: set[int] = set()
            for chunk in chunks(tuple(existing)):
                result = await self._session.execute(
                    select(PlaylistEntryRow.playlist_id).where(PlaylistEntryRow.track_id.in_(list(chunk))).distinct()
                )
                playlist_pks.update(int(row[0]) for row in result.all())

            for playlist_pk in sorted(playlist_pks):
                await self._compact_playlist(playlist_pk, existing)

            deleted = 0
            for chunk in chunks(tuple(existing)):
                result = await self._session.execute(delete(_TRACKS).where(_TRACKS.c.track_id.in_(list(chunk))))
                deleted += int(getattr(result, "rowcount", 0) or 0)
            await self._session.flush()
            return deleted
        except SQLAlchemyError as exc:
            raise_mapped(exc, operation="hard delete tracks")

    async def _compact_playlist(self, playlist_pk: int, deleted_tracks: set[str]) -> None:
        rows = (
            await self._session.execute(
                select(PlaylistEntryRow.position, PlaylistEntryRow.track_id)
                .where(PlaylistEntryRow.playlist_id == playlist_pk)
                .order_by(PlaylistEntryRow.position.asc())
            )
        ).all()
        remaining = [(position, track_id) for position, track_id in rows if track_id not in deleted_tracks]
        await self._session.execute(delete(_PLAYLIST_ENTRIES).where(_PLAYLIST_ENTRIES.c.playlist_id == playlist_pk))
        if not remaining:
            return
        values = [
            {"playlist_id": playlist_pk, "position": index, "track_id": track_id}
            for index, (_position, track_id) in enumerate(remaining)
        ]
        for chunk in chunks(values):
            await self._session.execute(insert(_PLAYLIST_ENTRIES), list(chunk))


__all__ = ["SqlDeletionRepository"]
