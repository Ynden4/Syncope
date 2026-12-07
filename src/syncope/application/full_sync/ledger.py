"""Deterministic action ordering of one sealed full-sync plan (ADR-0033)."""

from __future__ import annotations

from syncope.application.full_sync.models import (
    FullSyncActionKind,
    FullSyncPhase,
    FullSyncPlan,
)
from syncope.application.full_sync.ports import PlannedFullSyncAction
from syncope.domain.tracks.models import TrackId


def planned_actions(plan: FullSyncPlan) -> tuple[PlannedFullSyncAction, ...]:
    """Enumerate every journaled action in phase order."""
    result: list[PlannedFullSyncAction] = []

    def add(
        phase: FullSyncPhase,
        kind: FullSyncActionKind,
        subplan_index: int,
        device_id: str | None,
        path: str | None,
        track_id: TrackId | None = None,
    ) -> None:
        result.append(
            PlannedFullSyncAction(
                index=len(result),
                phase=phase,
                kind=kind,
                subplan_index=subplan_index,
                device_id=device_id,
                path=path,
                track_id=track_id,
            )
        )

    for index, _action in enumerate(plan.catalog_plan.actions):
        add(FullSyncPhase.CATALOG_COPY, FullSyncActionKind.CATALOG_COPY, index, None, None)
    writes = tuple(
        sorted(
            plan.playlist_plan.writes,
            key=lambda write: (write.pair_id, write.target.location.device_id.value),
        )
    )
    for index, write in enumerate(writes):
        add(
            FullSyncPhase.PLAYLIST_WRITE,
            FullSyncActionKind.PLAYLIST_WRITE,
            index,
            write.target.location.device_id.value,
            write.target.location.raw_path,
        )
    for index, guard in enumerate(plan.deletion_plan.playlist_purges):
        add(
            FullSyncPhase.OMNI_DELETE,
            FullSyncActionKind.PLAYLIST_PURGE,
            index,
            guard.original.location.device_id.value,
            guard.original.location.raw_path,
        )
    for index, deletion in enumerate(plan.deletion_plan.playlist_deletes):
        add(
            FullSyncPhase.OMNI_DELETE,
            FullSyncActionKind.PLAYLIST_DELETE,
            index,
            deletion.target.location.device_id.value,
            deletion.target.location.raw_path,
        )
    for index, unlink in enumerate(plan.deletion_plan.unlinks):
        add(
            FullSyncPhase.OMNI_DELETE,
            FullSyncActionKind.AUDIO_UNLINK,
            index,
            unlink.target.location.device_id.value,
            unlink.target.location.raw_path,
            unlink.track_id,
        )
    for index, copy in enumerate(plan.catalog_plan.actions):
        add(
            FullSyncPhase.DATABASE_CLEANUP,
            FullSyncActionKind.CATALOG_INGEST,
            index,
            copy.target.device_id.value,
            copy.target.raw_path,
        )
    delete_offset = 0
    for index, track_id in enumerate(plan.deletion_plan.catalog_delete_track_ids):
        add(
            FullSyncPhase.DATABASE_CLEANUP,
            FullSyncActionKind.CATALOG_DELETE,
            index,
            None,
            None,
            track_id,
        )
        delete_offset = index + 1
    for index, track_id in enumerate(plan.deletion_plan.merged_track_ids):
        add(
            FullSyncPhase.DATABASE_CLEANUP,
            FullSyncActionKind.CATALOG_DELETE,
            delete_offset + index,
            None,
            None,
            track_id,
        )
    add(FullSyncPhase.DATABASE_CLEANUP, FullSyncActionKind.DATABASE_COMMIT, 0, None, None)
    return tuple(result)


def action_indices(plan: FullSyncPlan, kind: FullSyncActionKind) -> tuple[int, ...]:
    return tuple(action.index for action in planned_actions(plan) if action.kind is kind)


__all__ = ["action_indices", "planned_actions"]
