"""Guarded execution of the OmniDelete phase of a full-sync plan (ADR-0033)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

from syncope.application.deletion.guards import DeletionGuards, GuardOutcome
from syncope.application.deletion.models import DeletionStepState
from syncope.application.full_sync.models import FullSyncActionKind, FullSyncDeletionPlan
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.ports import BaseDevice

ActionCallback = Callable[[FullSyncActionKind, int, GuardOutcome], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class DeletionExecutionReport:
    """Counters and terminal state of one destructive phase."""

    purges: tuple[GuardOutcome, ...] = ()
    playlist_deletes: tuple[GuardOutcome, ...] = ()
    unlinks: tuple[GuardOutcome, ...] = ()
    stopped: bool = False
    deleted_tracks: int = 0

    @property
    def _outcomes(self) -> tuple[GuardOutcome, ...]:
        return (*self.purges, *self.playlist_deletes, *self.unlinks)

    @property
    def failed(self) -> int:
        return sum(1 for outcome in self._outcomes if outcome.state is DeletionStepState.FAILED)

    @property
    def uncertain(self) -> int:
        return sum(1 for outcome in self._outcomes if outcome.state is DeletionStepState.UNCERTAIN)

    @property
    def completed(self) -> int:
        return sum(1 for outcome in self._outcomes if outcome.state is DeletionStepState.DONE)

    @property
    def ok(self) -> bool:
        return not self.stopped and self.failed == 0 and self.uncertain == 0


class FullSyncDeletionExecutor:
    """Rewrite sealed playlists, then unlink exact audio files, each guarded."""

    def __init__(
        self,
        devices: Mapping[DeviceId, tuple[object, BaseDevice]],
        *,
        guards: DeletionGuards | None = None,
        reader_factory: object | None = None,
        publisher_factory: object | None = None,
    ) -> None:
        self._guards = (
            guards
            if guards is not None
            else DeletionGuards(
                devices,
                reader_factory,  # type: ignore[arg-type]
                publisher_factory,  # type: ignore[arg-type]
            )
        )

    async def execute(
        self,
        plan: FullSyncDeletionPlan,
        *,
        on_action: ActionCallback | None = None,
        is_stopping: Callable[[], bool] = lambda: False,
        finalize_database: Callable[[], Awaitable[int]] | None = None,
    ) -> DeletionExecutionReport:
        """Rewrite playlists first, then unlink audio, then finalize the database.

        Any non-`DONE` outcome stops the phase, and the database finalizer runs
        only after every action succeeded.
        """
        purges: list[GuardOutcome] = []
        playlist_deletes: list[GuardOutcome] = []
        unlinks: list[GuardOutcome] = []

        def report(*, stopped: bool = False, deleted_tracks: int = 0) -> DeletionExecutionReport:
            return DeletionExecutionReport(
                purges=tuple(purges),
                playlist_deletes=tuple(playlist_deletes),
                unlinks=tuple(unlinks),
                stopped=stopped,
                deleted_tracks=deleted_tracks,
            )

        for index, guard in enumerate(plan.playlist_purges):
            if is_stopping():
                return report(stopped=True)
            if on_action is not None:
                await on_action(
                    FullSyncActionKind.PLAYLIST_PURGE,
                    index,
                    GuardOutcome(DeletionStepState.RUNNING),
                )
            outcome = await self._guards.rewrite(guard)
            purges.append(outcome)
            if on_action is not None:
                await on_action(FullSyncActionKind.PLAYLIST_PURGE, index, outcome)
            if outcome.state is not DeletionStepState.DONE:
                return report()
        for index, deletion in enumerate(plan.playlist_deletes):
            if is_stopping():
                return report(stopped=True)
            if on_action is not None:
                await on_action(
                    FullSyncActionKind.PLAYLIST_DELETE,
                    index,
                    GuardOutcome(DeletionStepState.RUNNING),
                )
            outcome = await self._guards.unlink(deletion.target)
            playlist_deletes.append(outcome)
            if on_action is not None:
                await on_action(FullSyncActionKind.PLAYLIST_DELETE, index, outcome)
            if outcome.state is not DeletionStepState.DONE:
                return report()
        for index, unlink in enumerate(plan.unlinks):
            if is_stopping():
                return report(stopped=True)
            if on_action is not None:
                await on_action(
                    FullSyncActionKind.AUDIO_UNLINK,
                    index,
                    GuardOutcome(DeletionStepState.RUNNING),
                )
            outcome = await self._guards.unlink(unlink.target)
            unlinks.append(outcome)
            if on_action is not None:
                await on_action(FullSyncActionKind.AUDIO_UNLINK, index, outcome)
            if outcome.state is not DeletionStepState.DONE:
                return report()
        if is_stopping():
            return report(stopped=True)
        deleted = 0 if finalize_database is None else await finalize_database()
        return report(deleted_tracks=deleted)


__all__ = ["DeletionExecutionReport", "FullSyncDeletionExecutor"]
