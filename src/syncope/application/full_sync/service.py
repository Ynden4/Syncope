"""Durable execution of one sealed full-sync plan (ADR-0033)."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from syncope.application.catalog_sync.executor import SyncExecutor
from syncope.application.catalog_sync.task_executor import SyncTaskExecutor
from syncope.application.deletion.guards import DeletionGuards, GuardOutcome
from syncope.application.deletion.models import DeletionStepState
from syncope.application.devices.ports import (
    DeviceRegistryProtocol,
    DeviceTransportProviderProtocol,
    TransportLeaseProtocol,
)
from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.full_sync import FullSyncRunOutcome
from syncope.application.dto.tasks import (
    FullSyncTaskContext,
    FullSyncTaskProgress,
    FullSyncTaskSummary,
    FullSyncTaskWarning,
    TaskError,
    TaskId,
)
from syncope.application.errors import InvalidRequestError, SyncEvidenceError
from syncope.application.evidence import HashingBudget, TransportEvidenceReader, full_sha256
from syncope.application.full_sync.deletion_executor import FullSyncDeletionExecutor
from syncope.application.full_sync.deletion_planner import (
    deletion_config_fingerprint,
    select_playlist_pairs,
)
from syncope.application.full_sync.errors import FullSyncApplyError, FullSyncError
from syncope.application.full_sync.models import (
    FullSyncActionKind,
    FullSyncActionState,
    FullSyncPhase,
    FullSyncPlan,
)
from syncope.application.full_sync.orchestrator import FullSyncOrchestrator
from syncope.application.full_sync.service_support import PlaylistPairCleanupStore, _count_kind, _seconds
from syncope.application.playlists.sync.models import (
    AudioGuard,
    PlaylistSyncStepState,
)
from syncope.application.playlists.sync.reads import PlaylistSyncReads
from syncope.application.playlists.sync.service import PlaylistSyncService
from syncope.application.playlists.sync.writer import LinkPersister, PlaylistSyncWriter
from syncope.application.settings.enums import MissingPlaylistsMode
from syncope.application.settings.pairs import PlaylistPairs, playlist_pair_digest
from syncope.application.settings.policies import DeletionPlaylistsPolicy, FullSyncSettings
from syncope.application.tasks.ports import TaskUnitOfWorkFactory
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.playlists.paths import normalize_playlist_location
from syncope.domain.sync.models import SyncActionKind
from syncope.domain.tracks.models import TrackId, TrackLocationObservation

if TYPE_CHECKING:
    from syncope.application.playlists.ports import PlaylistReaderFactory
    from syncope.application.playlists.sync.writer import PublisherFactory


class FullSyncTaskService:
    """Acquire devices, run the phases in order and own the full-sync ledger."""

    def __init__(
        self,
        registry: DeviceRegistryProtocol,
        transports: DeviceTransportProviderProtocol,
        uow_factory: TaskUnitOfWorkFactory,
        catalog: SyncTaskExecutor,
        sync_executor: SyncExecutor,
        playlist_service: PlaylistSyncService,
        playlist_reads: PlaylistSyncReads,
        reader_factory: PlaylistReaderFactory | None,
        publisher_factory: PublisherFactory | None,
        *,
        playlist_pairs: PlaylistPairs | None = None,
        settings: FullSyncSettings | None = None,
        link_persister: LinkPersister | None = None,
        playlist_create_missing: bool = False,
        pair_store: PlaylistPairCleanupStore | None = None,
        evidence: TransportEvidenceReader | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._registry = registry
        self._transports = transports
        self._uow_factory = uow_factory
        self._catalog = catalog
        self._sync_executor = sync_executor
        self._playlist_service = playlist_service
        self._playlist_reads = playlist_reads
        self._reader_factory = reader_factory
        self._publisher_factory = publisher_factory
        self._playlist_pairs = playlist_pairs
        self._settings = settings
        self._deletion_policy: DeletionPlaylistsPolicy | None = (
            None if settings is None else settings.deletion_playlists
        )
        self._link_persister = link_persister
        self._playlist_create_missing = playlist_create_missing
        self._pair_store = pair_store

        self._evidence = evidence if evidence is not None else TransportEvidenceReader()
        self._clock = clock
        self._monotonic = monotonic

    async def execute(
        self,
        task_id: TaskId,
        context: FullSyncTaskContext,
        *,
        on_progress: Callable[[FullSyncTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> FullSyncRunOutcome:
        async with self._uow_factory() as uow:
            stored = await uow.full_sync.get(task_id)
        if stored is None:
            raise FullSyncApplyError("the full-sync run ledger is missing", code="full_sync_ledger_missing")
        plan = stored.plan
        if plan.plan_id != context.plan_id:
            raise FullSyncApplyError("the stored plan does not match the task context", code="full_sync_stale_plan")
        if plan.scope_policy.value != context.scope_policy:
            raise FullSyncApplyError(
                "the task scope policy does not match the sealed plan", code="full_sync_stale_plan"
            )
        left = self._registry.get(plan.left_device_id)
        right = self._registry.get(plan.right_device_id)
        await self._validate_live_scope(plan, left, right, context)
        actions = {action.index: action for action in stored.actions}
        states = {action.index: action.state for action in stored.actions}
        started = self._monotonic()

        async def mark(
            index: int,
            state: FullSyncActionState,
            code: str | None = None,
            observation: str | None = None,
        ) -> None:
            async with self._uow_factory() as uow:
                await uow.full_sync.mark_action(
                    task_id,
                    index,
                    state,
                    code=code,
                    observation=observation,
                )
                await uow.commit()
            states[index] = state
            on_progress(self._progress(plan, states, deleted=0))

        def global_index(kind: FullSyncActionKind, subplan_index: int) -> int:
            for index, action in actions.items():
                if action.kind is kind and action.subplan_index == subplan_index:
                    return index
            raise FullSyncApplyError(
                f"the ledger has no {kind.value} action {subplan_index}",
                code="full_sync_ledger_invalid",
            )

        async def set_phase(phase: FullSyncPhase) -> None:
            async with self._uow_factory() as uow:
                await uow.full_sync.set_phase(task_id, phase)
                await uow.commit()

        async def set_state(state: str, code: str | None = None) -> None:
            async with self._uow_factory() as uow:
                await uow.full_sync.set_run_state(task_id, state, code)
                await uow.commit()

        async def catalog_step(index: int, state: object, code: str | None) -> None:
            mapping = {
                "running": FullSyncActionState.RUNNING,
                "done": FullSyncActionState.DONE,
                "failed": FullSyncActionState.FAILED,
                "uncertain": FullSyncActionState.UNCERTAIN,
            }
            value = getattr(state, "value", state)
            await mark(
                global_index(FullSyncActionKind.CATALOG_COPY, index),
                mapping.get(str(value), FullSyncActionState.FAILED),
                code,
            )

        leases: list[TransportLeaseProtocol] = []
        devices: dict[DeviceId, tuple[DeviceEntry, BaseDevice]] = {}

        async def run_catalog_copy() -> None:
            await set_phase(FullSyncPhase.CATALOG_COPY)
            copy_result = await self._sync_executor.execute(
                plan.catalog_plan,
                task_id=task_id,
                on_progress=None,
                is_stopping=is_stopping,
                persist_steps=False,
                on_step=catalog_step,
            )
            if is_stopping():
                raise asyncio.CancelledError
            if (
                copy_result.failed
                or copy_result.uncertain
                or copy_result.pending
                or copy_result.completed != len(plan.catalog_plan.actions)
                or copy_result.error is not None
            ):
                code = "full_sync_copy_failed" if copy_result.error is None else copy_result.error.code
                raise FullSyncApplyError("catalog copy did not finish", code=code)
            left_lease = await self._transports.acquire(left)
            leases.append(left_lease)
            right_lease = await self._transports.acquire(right)
            leases.append(right_lease)
            if left.device is None or right.device is None:
                raise InvalidRequestError("full-sync devices have no validated descriptors")
            devices.update(
                {
                    left.device_id: (left, left_lease.device),
                    right.device_id: (right, right_lease.device),
                }
            )

        async def run_playlist_write() -> None:
            await set_phase(FullSyncPhase.PLAYLIST_WRITE)
            await self._run_playlist_phase(
                plan,
                task_id,
                devices,
                states,
                mark,
                global_index,
                is_stopping,
            )

        async def run_database_cleanup() -> None:
            # The final transaction runs inside the OmniDelete executor through
            # `finalize_database` so action rows and mutation share one phase.
            return None

        async def deletion_action(
            kind: FullSyncActionKind,
            subplan_index: int,
            outcome: GuardOutcome,
        ) -> None:
            state = {
                DeletionStepState.RUNNING: FullSyncActionState.RUNNING,
                DeletionStepState.DONE: FullSyncActionState.DONE,
                DeletionStepState.FAILED: FullSyncActionState.FAILED,
                DeletionStepState.UNCERTAIN: FullSyncActionState.UNCERTAIN,
            }[outcome.state]
            await mark(
                global_index(kind, subplan_index),
                state,
                outcome.code,
                None if outcome.observation is None else str(outcome.observation),
            )

        from syncope.application.full_sync.ledger import planned_actions

        cleanup_actions = tuple(
            action
            for action in planned_actions(plan)
            if action.phase is FullSyncPhase.DATABASE_CLEANUP and action.kind is not FullSyncActionKind.DATABASE_COMMIT
        )

        async def finalize_database() -> int:
            await set_phase(FullSyncPhase.DATABASE_CLEANUP)
            for action in cleanup_actions:
                await mark(action.index, FullSyncActionState.RUNNING)
            try:
                deleted = await self._database_cleanup(
                    plan,
                    task_id,
                    devices,
                    states,
                    left,
                    right,
                )
                await self._cleanup_playlist_config(plan)
            except BaseException:
                for action in cleanup_actions:
                    with contextlib.suppress(Exception):
                        await mark(
                            action.index,
                            FullSyncActionState.FAILED,
                            "full_sync_cleanup_failed",
                        )
                raise
            for action in cleanup_actions:
                await mark(action.index, FullSyncActionState.DONE)
            await mark(
                global_index(FullSyncActionKind.DATABASE_COMMIT, 0),
                FullSyncActionState.DONE,
            )
            return deleted

        def make_deletion_executor() -> FullSyncDeletionExecutor:
            return FullSyncDeletionExecutor(
                devices,
                guards=DeletionGuards(devices, self._reader_factory, self._publisher_factory),
            )

        try:
            async with self._uow_factory() as uow:
                await uow.full_sync.set_run_state(task_id, "running")
                await uow.commit()
            orchestrator = FullSyncOrchestrator(make_deletion_executor)
            report = await orchestrator.run(
                plan,
                run_catalog_copy=run_catalog_copy,
                run_playlist_write=run_playlist_write,
                run_database_cleanup=run_database_cleanup,
                on_deletion_action=deletion_action,
                finalize_database=finalize_database,
                is_stopping=is_stopping,
            )
            if report.stopped:
                await set_state("cancelled", "full_sync_cancelled")
                raise asyncio.CancelledError
            if report.error is not None:
                await set_state("failed", report.error.code)
                outcome = self._outcome(
                    plan,
                    states,
                    started,
                    TaskError(report.error.code, str(report.error)),
                )
                await self._finish_run(task_id, outcome)
                return outcome
            deleted = report.deleted_tracks
            on_progress(self._progress(plan, states, deleted=deleted))
            outcome = self._outcome(plan, states, started, None, deleted=deleted)
            await self._finish_run(task_id, outcome)
            return outcome
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await set_state("cancelled", "full_sync_cancelled")
            raise
        except FullSyncError as exc:
            with contextlib.suppress(Exception):
                await set_state("failed", exc.code)
            outcome = self._outcome(plan, states, started, TaskError(exc.code, str(exc)))
            await self._finish_run(task_id, outcome)
            return outcome
        except Exception as exc:
            with contextlib.suppress(Exception):
                await set_state("failed", "full_sync_failed")
            outcome = self._outcome(
                plan,
                states,
                started,
                TaskError("full_sync_failed", f"{type(exc).__name__}: {exc}"[:500]),
            )
            await self._finish_run(task_id, outcome)
            return outcome
        finally:
            for lease in reversed(leases):
                with contextlib.suppress(BaseException):
                    await lease.aclose()

    async def _finish_run(self, task_id: TaskId, outcome: FullSyncRunOutcome) -> None:
        """Persist the terminal result flags before the task summary is written."""
        warnings = tuple(f"{item.code}:{item.severity}:{item.message}" for item in outcome.summary.warnings)
        async with self._uow_factory() as uow:
            await uow.full_sync.finish(
                task_id,
                complete=outcome.summary.complete,
                requires_new_plan=outcome.error is not None,
                warnings=warnings,
                error_code=None if outcome.error is None else outcome.error.code,
            )
            await uow.commit()

    async def _validate_live_scope(
        self,
        plan: FullSyncPlan,
        left: DeviceEntry,
        right: DeviceEntry,
        context: FullSyncTaskContext,
    ) -> None:
        live = await self._catalog.prepare(
            left,
            right,
            slot=context.slot,
            pair_id=context.pair_id,
            plan_id=plan.plan_id,
        )
        if live.config_fingerprint != plan.catalog_plan.config_fingerprint:
            raise FullSyncApplyError("catalog sync configuration changed", code="full_sync_stale_plan")
        selected = None
        if self._playlist_pairs is not None:
            if left.device is None or right.device is None:
                raise FullSyncApplyError(
                    "devices have no validated descriptors",
                    code="full_sync_stale_plan",
                )
            selected = select_playlist_pairs(
                self._playlist_pairs,
                {left.device_id: left.device, right.device_id: right.device},
                left.device_id,
                right.device_id,
                plan.playlist_plan.requested_pair_id,
                create_missing=self._playlist_create_missing,
            )
        missing_entries_mode = None if self._settings is None else self._settings.missing_entries
        preparation = await self._playlist_service.prepare(
            left,
            right,
            plan.playlist_plan.requested_pair_id,
            pair_ids=(
                None
                if selected is None or plan.playlist_plan.requested_pair_id is not None
                else tuple(pair.id for pair in selected.pairs)
            ),
            missing_entries_mode=missing_entries_mode,
        )
        if preparation.config_fingerprint != plan.playlist_plan.config_fingerprint:
            raise FullSyncApplyError("playlist sync configuration changed", code="full_sync_stale_plan")
        for deletion in plan.deletion_plan.playlist_deletes:
            if self._pair_store is not None:
                try:
                    current_digest = await self._pair_store.pair_digest(deletion.pair_id)
                except Exception:
                    current_digest = None
            else:
                pair = (
                    None
                    if self._playlist_pairs is None
                    else next((item for item in self._playlist_pairs.pairs if item.id == deletion.pair_id), None)
                )
                current_digest = None if pair is None else playlist_pair_digest(pair)
            if current_digest != deletion.expected_pair_digest:
                raise FullSyncApplyError(
                    "playlist pair configuration changed before apply",
                    code="full_sync_playlist_config_conflict",
                )
        if selected is not None and self._deletion_policy is not None:
            expected = deletion_config_fingerprint(
                plan=plan.catalog_plan,
                selected=selected,
                policy=self._deletion_policy,
                scope_policy=plan.scope_policy,
                missing_playlists=(
                    self._settings.missing_playlists if self._settings is not None else MissingPlaylistsMode.KEEP
                ),
            )
            if expected != plan.deletion_plan.config_fingerprint:
                raise FullSyncApplyError(
                    "full-sync deletion configuration changed",
                    code="full_sync_stale_plan",
                )

    async def _run_playlist_phase(
        self,
        plan: FullSyncPlan,
        task_id: TaskId,
        devices: Mapping[DeviceId, tuple[DeviceEntry, BaseDevice]],
        states: dict[int, FullSyncActionState],
        mark: Callable[[int, FullSyncActionState, str | None, str | None], Awaitable[None]],
        global_index: Callable[[FullSyncActionKind, int], int],
        is_stopping: Callable[[], bool],
    ) -> None:
        if not plan.playlist_plan.writes:
            return

        async def verify_projected(guard: AudioGuard) -> bool:
            if not guard.projected:
                return False
            index = self._copy_action_index(plan, guard.fact.location)
            if index is None or states.get(index) is not FullSyncActionState.DONE:
                return False
            entry = devices.get(guard.fact.location.device_id)
            if entry is None or entry[0].device is None:
                return False
            try:
                observed = await self._evidence.observe(
                    entry[1],
                    entry[0].device,
                    (guard.fact.location,),
                )
            except SyncEvidenceError:
                return False
            fact = observed[0]
            if (
                fact is None
                or fact.size != guard.fact.size
                or _seconds(fact.modified_at) != _seconds(guard.fact.modified_at)
            ):
                return False
            if guard.fact.sha256 is not None:
                try:
                    digest = await full_sha256(
                        entry[1],
                        entry[0].device,
                        guard.fact.location,
                        size=fact.size,
                        modified_at=fact.modified_at,
                        budget=HashingBudget(),
                    )
                except Exception:
                    return False
                if digest != guard.fact.sha256:
                    return False
            return True

        publisher_factory = self._publisher_factory
        if publisher_factory is None:
            raise FullSyncApplyError(
                "full sync requires a playlist publisher",
                code="full_sync_playlist_unavailable",
            )
        writer = PlaylistSyncWriter(
            self._playlist_reads,
            publisher_factory,
            link_persister=self._link_persister,
            projected_guard_verifier=verify_projected,
        )

        async def on_start(index: int, write: object, original: bytes | None) -> None:
            del write, original
            await mark(
                global_index(FullSyncActionKind.PLAYLIST_WRITE, index),
                FullSyncActionState.RUNNING,
                None,
                None,
            )

        async def on_finish(index: int, outcome: object) -> None:
            state = getattr(outcome, "state", PlaylistSyncStepState.FAILED)
            mapping = {
                PlaylistSyncStepState.DONE: FullSyncActionState.DONE,
                PlaylistSyncStepState.PENDING: FullSyncActionState.PENDING,
                PlaylistSyncStepState.FAILED: FullSyncActionState.FAILED,
                PlaylistSyncStepState.UNCERTAIN: FullSyncActionState.UNCERTAIN,
            }
            observation = getattr(outcome, "observation", None)
            await mark(
                global_index(FullSyncActionKind.PLAYLIST_WRITE, index),
                mapping.get(state, FullSyncActionState.FAILED),
                getattr(outcome, "code", None),
                None if observation is None else observation.value,
            )

        outcomes = await writer.apply(
            plan.playlist_plan,
            devices,
            is_stopping=is_stopping,
            on_start=on_start,
            on_finish=on_finish,
        )
        del task_id
        failed = [outcome for outcome in outcomes if outcome.state is not PlaylistSyncStepState.DONE]
        if failed:
            if is_stopping():
                raise asyncio.CancelledError
            raise FullSyncApplyError(
                "one or more playlist writes failed",
                code="full_sync_playlist_failed",
            )
        if len(outcomes) != len(plan.playlist_plan.writes):
            raise FullSyncApplyError(
                "the playlist phase did not account for every write",
                code="full_sync_playlist_incomplete",
            )

    async def _database_cleanup(
        self,
        plan: FullSyncPlan,
        task_id: TaskId,
        devices: Mapping[DeviceId, tuple[DeviceEntry, BaseDevice]],
        states: Mapping[int, FullSyncActionState],
        left: DeviceEntry,
        right: DeviceEntry,
    ) -> int:
        del left, right
        # Every journaled action must be done before any database row changes.
        from syncope.application.full_sync.ledger import planned_actions

        for action in planned_actions(plan):
            if action.phase is FullSyncPhase.DATABASE_CLEANUP:
                continue
            if states.get(action.index) is not FullSyncActionState.DONE:
                raise FullSyncApplyError(
                    "a journaled action is not done before database cleanup",
                    code="full_sync_cleanup_blocked",
                )
        observations: dict[TrackId, list[TrackLocationObservation]] = {}
        merges: dict[TrackId, TrackId] = {}
        delete_ids = plan.deletion_plan.catalog_delete_track_ids + plan.deletion_plan.merged_track_ids
        delete_id_set = set(delete_ids)
        now = self._clock()
        for copy_action in plan.catalog_plan.actions:
            if copy_action.kind is not SyncActionKind.COPY or copy_action.source is None:
                continue
            owner_index = self._copy_action_index(plan, copy_action.target)
            if owner_index is None or states.get(owner_index) is not FullSyncActionState.DONE:
                raise FullSyncApplyError(
                    "a catalog COPY is not done before database cleanup",
                    code="full_sync_cleanup_blocked",
                )
            entry = devices.get(copy_action.target.device_id)
            if entry is None or entry[0].device is None:
                raise FullSyncApplyError("database cleanup lost a target transport", code="full_sync_cleanup_blocked")
            observed = await self._evidence.observe(entry[1], entry[0].device, (copy_action.target,))
            fact = observed[0]
            if fact is None:
                raise FullSyncApplyError(
                    "a copied target disappeared before database cleanup",
                    code="full_sync_cleanup_blocked",
                )
            if (copy_action.expected_size is not None and fact.size != copy_action.expected_size) or (
                copy_action.expected_modified_at is not None
                and _seconds(fact.modified_at) != _seconds(copy_action.expected_modified_at)
            ):
                raise FullSyncApplyError(
                    "a copied target facts changed before database cleanup",
                    code="full_sync_cleanup_blocked",
                )
            if copy_action.expected_sha256 is not None:
                try:
                    digest = await full_sha256(
                        entry[1],
                        entry[0].device,
                        copy_action.target,
                        size=fact.size,
                        modified_at=fact.modified_at,
                        budget=HashingBudget(),
                    )
                except Exception as exc:
                    raise FullSyncApplyError(
                        "a copied target digest cannot be verified",
                        code="full_sync_cleanup_blocked",
                    ) from exc
                if digest != copy_action.expected_sha256:
                    raise FullSyncApplyError(
                        "a copied target digest changed before database cleanup",
                        code="full_sync_cleanup_blocked",
                    )
            source_key = self._source_key(copy_action, devices)
            target_key = location_keys(copy_action.target).path_key
            async with self._uow_factory() as uow:
                owners = await uow.catalog.lookup_locations(
                    [
                        (copy_action.source.device_id, source_key),
                        (copy_action.target.device_id, target_key),
                    ]
                )
            owner = owners.get((copy_action.source.device_id.value, source_key))
            if owner is None:
                raise FullSyncApplyError(
                    "a copied source has no catalog owner",
                    code="full_sync_cleanup_blocked",
                )
            target_owner = owners.get((copy_action.target.device_id.value, target_key))
            if (
                target_owner is not None
                and target_owner.track_id != owner.track_id
                and target_owner.track_id in delete_id_set
            ):
                merges[target_owner.track_id] = owner.track_id
            observations.setdefault(owner.track_id, []).append(
                TrackLocationObservation(
                    location=copy_action.target,
                    size=fact.size,
                    modified_at=fact.modified_at,
                    last_observed_at=now,
                    source_task_id=task_id.value,
                )
            )
        rechecked_ids = tuple(
            track_id for track_id in plan.deletion_plan.catalog_delete_track_ids if track_id not in merges
        )
        external = await self._external_refs(plan, rechecked_ids, devices)
        if external:
            raise FullSyncApplyError(
                "external playlist references appeared before database cleanup",
                code="full_sync_cleanup_external_refs",
                partial=True,
            )
        async with self._uow_factory() as uow:
            if plan.deletion_plan.playlist_deletes:
                await uow.playlists.remove_playlist_locations(
                    tuple(deletion.target.location for deletion in plan.deletion_plan.playlist_deletes)
                )
            for stale_id, copied_id in sorted(merges.items(), key=lambda item: item[0].value):
                await uow.playlists.reassign_track_references(stale_id, copied_id)
            # Stale target owners must release their unique path before the new
            # source location can be attached.
            deleted = await uow.deletion.hard_delete_tracks(delete_ids)
            for track_id, items in observations.items():
                await uow.catalog.ingest_locations(track_id, tuple(items))
            await uow.commit()
        return deleted

    async def _cleanup_playlist_config(self, plan: FullSyncPlan) -> None:
        """Apply sealed pair removals after the database transaction commits."""
        for deletion in plan.deletion_plan.playlist_deletes:
            if self._pair_store is None:
                raise FullSyncApplyError(
                    "the playlist pair store is unavailable",
                    code="full_sync_playlist_config_conflict",
                )
            try:
                await self._pair_store.cleanup_playlist_pair(
                    deletion.pair_id,
                    deletion.expected_pair_digest,
                    manual=deletion.manual,
                )
            except Exception as exc:
                raise FullSyncApplyError(
                    "playlist pair configuration changed after planning",
                    code="full_sync_playlist_config_conflict",
                ) from exc

    async def _external_refs(
        self,
        plan: FullSyncPlan,
        track_ids: tuple[TrackId, ...],
        devices: Mapping[DeviceId, tuple[DeviceEntry, BaseDevice]],
    ) -> frozenset[str]:
        """Re-read playlist references outside the sealed pair before commit."""
        if not track_ids:
            return frozenset()
        pair_id = plan.playlist_plan.requested_pair_id
        if pair_id is None or self._playlist_pairs is None:
            return frozenset()
        pair = next((item for item in self._playlist_pairs.pairs if item.id == pair_id), None)
        if pair is None:
            raise FullSyncApplyError(
                "the selected playlist pair disappeared before database cleanup",
                code="full_sync_cleanup_blocked",
            )
        keys: set[tuple[str, str]] = set()
        for device_id in (plan.left_device_id, plan.right_device_id):
            ref = pair.refs.get(device_id.value)
            entry = devices.get(device_id)
            if ref is None or entry is None or entry[0].device is None:
                continue
            location = normalize_playlist_location(
                entry[0].device,
                DeviceLocation(device_id=device_id, raw_path=ref.path),
            )
            keys.add((device_id.value, location_keys(location).path_key))
        async with self._uow_factory() as uow:
            return frozenset(
                await uow.playlists.track_ids_referenced_outside(
                    track_ids,
                    excluded_locations=tuple(sorted(keys)),
                )
            )

    @staticmethod
    def _source_key(
        action: object,
        devices: Mapping[DeviceId, tuple[DeviceEntry, BaseDevice]],
    ) -> str:
        source = getattr(action, "source", None)
        assert source is not None
        entry = devices[source.device_id]
        assert entry[0].device is not None
        return location_keys(source).path_key

    @staticmethod
    def _copy_action_index(plan: FullSyncPlan, target: DeviceLocation) -> int | None:
        for index, action in enumerate(plan.catalog_plan.actions):
            if action.kind is SyncActionKind.COPY and action.target == target:
                return index
        return None

    @staticmethod
    def _progress(
        plan: FullSyncPlan,
        states: Mapping[int, FullSyncActionState],
        *,
        deleted: int,
    ) -> FullSyncTaskProgress:
        from syncope.application.full_sync.ledger import planned_actions

        planned = planned_actions(plan)
        total = len(planned)
        done = sum(1 for state in states.values() if state is FullSyncActionState.DONE)
        failed = sum(1 for state in states.values() if state is FullSyncActionState.FAILED)
        uncertain = sum(1 for state in states.values() if state is FullSyncActionState.UNCERTAIN)

        def count(kind: FullSyncActionKind) -> int:
            return sum(
                1 for action in planned if action.kind is kind and states.get(action.index) is FullSyncActionState.DONE
            )

        return FullSyncTaskProgress(
            actions_total=total,
            completed=done,
            failed=failed,
            uncertain=uncertain,
            catalog_copies_done=count(FullSyncActionKind.CATALOG_COPY),
            playlist_writes_done=count(FullSyncActionKind.PLAYLIST_WRITE),
            purges_done=count(FullSyncActionKind.PLAYLIST_PURGE),
            playlist_deletes_done=count(FullSyncActionKind.PLAYLIST_DELETE),
            unlinks_done=count(FullSyncActionKind.AUDIO_UNLINK),
            deleted_tracks=deleted,
        )

    @staticmethod
    def _outcome(
        plan: FullSyncPlan,
        states: Mapping[int, FullSyncActionState],
        started: float,
        error: TaskError | None,
        *,
        deleted: int = 0,
    ) -> FullSyncRunOutcome:
        duration = max(0.0, time.monotonic() - started)
        planned = len(states)
        done = sum(1 for state in states.values() if state is FullSyncActionState.DONE)
        failed = sum(1 for state in states.values() if state is FullSyncActionState.FAILED)
        uncertain = sum(1 for state in states.values() if state is FullSyncActionState.UNCERTAIN)
        partial = plan.deletion_plan.partial
        summary = FullSyncTaskSummary(
            actions_total=planned,
            completed=done,
            failed=failed,
            uncertain=uncertain,
            complete=error is None and not partial,
            partial=partial,
            duration_seconds=duration,
            catalog_copies_done=_count_kind(plan, states, FullSyncActionKind.CATALOG_COPY),
            playlist_writes_done=_count_kind(plan, states, FullSyncActionKind.PLAYLIST_WRITE),
            purges_done=_count_kind(plan, states, FullSyncActionKind.PLAYLIST_PURGE),
            playlist_deletes_done=_count_kind(plan, states, FullSyncActionKind.PLAYLIST_DELETE),
            unlinks_done=_count_kind(plan, states, FullSyncActionKind.AUDIO_UNLINK),
            deleted_tracks=max(0, deleted - len(plan.deletion_plan.merged_track_ids)),
            merged_tracks=0 if error is not None else len(plan.deletion_plan.merged_track_ids),
            preserved_tracks=len(plan.deletion_plan.preserved_tracks),
            plan_id=plan.plan_id,
            warnings=tuple(
                FullSyncTaskWarning(
                    code=warning.code,
                    severity=warning.severity.value,
                    message=warning.message,
                )
                for warning in plan.deletion_plan.warnings
            ),
            blocked=False,
            requires_new_plan=error is not None,
            failed_action_ids=tuple(
                index for index, state in sorted(states.items()) if state is FullSyncActionState.FAILED
            ),
            uncertain_action_ids=tuple(
                index for index, state in sorted(states.items()) if state is FullSyncActionState.UNCERTAIN
            ),
        )
        return FullSyncRunOutcome(
            summary=summary,
            progress=FullSyncTaskService._progress(plan, states, deleted=deleted),
            plan_id=plan.plan_id,
            error=error,
        )


__all__ = ["FullSyncTaskService"]
