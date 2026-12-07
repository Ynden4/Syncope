"""Concrete playlist sync task service used by the task manager and CLI."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from syncope.application.devices.ports import DeviceTransportProviderProtocol
from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.tasks import PlaylistSyncTaskProgress, TaskId
from syncope.application.playlists.sync.errors import PlaylistPlanStaleError
from syncope.application.playlists.sync.executor import PlaylistSyncExecutor
from syncope.application.playlists.sync.models import FrozenPlaylistPlan
from syncope.application.playlists.sync.pairing import PlaylistPairDiscovery
from syncope.application.playlists.sync.planner import PlaylistSyncPlanner, PlaylistSyncPreparation
from syncope.application.playlists.sync.ports import (
    PlaylistDiscoveryOutcome,
    PlaylistSyncApplyOutcome,
    PlaylistSyncInspectOutcome,
    PlaylistSyncPlanOutcome,
    PlaylistSyncProgressCallback,
    StopCheck,
)
from syncope.application.settings.enums import MissingEntriesMode
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.ports import BaseDevice


class PlaylistSyncService:
    """Acquire transports for apply/inspect and delegate pure planning/discovery."""

    def __init__(
        self,
        discovery: PlaylistPairDiscovery,
        planner: PlaylistSyncPlanner,
        executor: PlaylistSyncExecutor,
        provider: DeviceTransportProviderProtocol,
    ) -> None:
        self._discovery = discovery
        self._planner = planner
        self._executor = executor
        self._provider = provider

    async def discover(
        self,
        left: DeviceEntry,
        right: DeviceEntry,
        *,
        save: bool,
        accept_unverified: bool = False,
        on_progress: PlaylistSyncProgressCallback | None = None,
        is_stopping: StopCheck = lambda: False,
    ) -> PlaylistDiscoveryOutcome:
        del is_stopping
        report = await self._discovery.discover(
            left.device_id,
            right.device_id,
            save=save,
            accept_unverified=accept_unverified,
        )
        if on_progress is not None:
            eligible = sum(1 for proposal in report.proposals if proposal.status == "eligible")
            ambiguous = sum(1 for proposal in report.proposals if proposal.status == "ambiguous")
            unverified = sum(1 for proposal in report.proposals if proposal.status == "unverified")
            on_progress(
                PlaylistSyncTaskProgress(
                    pairs_total=len(report.proposals),
                    blocked_pairs=ambiguous + unverified,
                    writes_total=0,
                    writes_done=0,
                    duplicates_reported=0,
                    duplicates_removed=0,
                )
            )
            del eligible
        return PlaylistDiscoveryOutcome(report=report)

    async def prepare(
        self,
        left: DeviceEntry,
        right: DeviceEntry,
        pair_id: str | None,
        *,
        pair_ids: Sequence[str] | None = None,
        missing_entries_mode: MissingEntriesMode | None = None,
    ) -> PlaylistSyncPreparation:
        return await self._planner.prepare(
            left.device_id,
            right.device_id,
            pair_id,
            pair_ids=pair_ids,
            missing_entries_mode=missing_entries_mode,
        )

    async def validate_apply(self, plan: FrozenPlaylistPlan) -> None:
        """Require the live scope/config to still match the sealed fingerprint."""
        try:
            preparation = await self._planner.prepare(
                plan.left_device_id,
                plan.right_device_id,
                plan.requested_pair_id,
            )
        except Exception as exc:
            raise PlaylistPlanStaleError("the live playlist configuration no longer matches the stored plan") from exc
        if preparation.config_fingerprint != plan.config_fingerprint:
            raise PlaylistPlanStaleError("the live playlist configuration changed since planning")

    async def plan(
        self,
        preparation: PlaylistSyncPreparation,
        *,
        on_progress: PlaylistSyncProgressCallback | None = None,
        is_stopping: StopCheck = lambda: False,
    ) -> PlaylistSyncPlanOutcome:
        del is_stopping
        plan = await self._planner.plan(preparation)
        if on_progress is not None:
            blocked = sum(1 for pair in plan.pairs if pair.blocking)
            duplicates = sum(len(pair.duplicates) for pair in plan.pairs)
            removed = sum(1 for pair in plan.pairs for item in pair.duplicates if item.removed)
            on_progress(
                PlaylistSyncTaskProgress(
                    pairs_total=len(plan.pairs),
                    pairs_done=len(plan.pairs),
                    writes_total=len(plan.writes),
                    writes_done=0,
                    blocked_pairs=blocked,
                    duplicates_reported=duplicates,
                    duplicates_removed=removed,
                )
            )
        return PlaylistSyncPlanOutcome(plan=plan, apply_available=bool(plan.writes))

    async def apply(
        self,
        plan_id: str,
        task_id: TaskId,
        left: DeviceEntry,
        right: DeviceEntry,
        *,
        on_progress: PlaylistSyncProgressCallback | None = None,
        is_stopping: StopCheck = lambda: False,
    ) -> PlaylistSyncApplyOutcome:
        left_lease = await self._provider.acquire(left)
        try:
            right_lease = await self._provider.acquire(right)
        except BaseException:
            await left_lease.aclose()
            raise
        try:
            devices: dict[DeviceId, tuple[DeviceEntry, BaseDevice]] = {
                left.device_id: (left, left_lease.device),
                right.device_id: (right, right_lease.device),
            }
            report = await self._executor.apply(plan_id, task_id, devices, is_stopping=is_stopping)
        finally:
            await right_lease.aclose()
            await left_lease.aclose()
        if on_progress is not None:
            done = sum(1 for outcome in report.outcomes if outcome.state.value == "done")
            on_progress(
                PlaylistSyncTaskProgress(
                    pairs_total=0,
                    writes_total=len(report.outcomes),
                    writes_done=done,
                    failed=report.failed,
                    uncertain=report.uncertain,
                )
            )
        return PlaylistSyncApplyOutcome(report=report)

    async def inspect(
        self,
        plan_id: str,
        left: DeviceEntry,
        right: DeviceEntry,
        *,
        backup_dir: Path | None = None,
    ) -> PlaylistSyncInspectOutcome:
        left_lease = await self._provider.acquire(left)
        try:
            right_lease = await self._provider.acquire(right)
        except BaseException:
            await left_lease.aclose()
            raise
        try:
            devices: dict[DeviceId, tuple[DeviceEntry, BaseDevice]] = {
                left.device_id: (left, left_lease.device),
                right.device_id: (right, right_lease.device),
            }
            report = await self._executor.inspect(plan_id, devices, backup_dir=backup_dir)
        finally:
            await right_lease.aclose()
            await left_lease.aclose()
        return PlaylistSyncInspectOutcome(report=report)


__all__ = ["PlaylistSyncService"]
