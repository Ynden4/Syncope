"""Support contracts and counters for durable full-sync execution."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Protocol

from syncope.application.full_sync.models import FullSyncActionKind, FullSyncActionState, FullSyncPlan
from syncope.application.settings.pairs import PlaylistPairs


def _seconds(value: datetime) -> int:
    return int(value.astimezone(UTC).timestamp())


class PlaylistPairCleanupStore(Protocol):
    """Narrow config-store surface used by sealed playlist deletions."""

    async def pair_digest(self, pair_id: str) -> str | None: ...

    async def cleanup_playlist_pair(
        self,
        pair_id: str,
        expected_pair_digest: str,
        *,
        manual: bool,
    ) -> PlaylistPairs: ...


def _count_kind(
    plan: FullSyncPlan,
    states: Mapping[int, FullSyncActionState],
    kind: FullSyncActionKind,
) -> int:
    from syncope.application.full_sync.ledger import planned_actions

    return sum(
        1
        for action in planned_actions(plan)
        if action.kind is kind and states.get(action.index) is FullSyncActionState.DONE
    )


__all__ = ["PlaylistPairCleanupStore"]
