"""Deletion application service: sealed plans, ordered execution and audit.

Device I/O never runs inside a database transaction. Every mutation is preceded
by a committed `running` transition and followed by an independent postcheck.
The final catalog transaction verifies exact owner sets and records `done` in
the same commit that hard-deletes the rows.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
from dataclasses import dataclass
from typing import Any, cast

from syncope.application.deletion.errors import (
    DeletionConfirmationRequiredError,
    DeletionCoverageUnprovenError,
    DeletionPlanNotFoundError,
    DeletionPlanNotResumableError,
    DeletionPlanStartedError,
    DeletionStalePlanError,
)
from syncope.application.deletion.guards import DeletionGuards, GuardOutcome
from syncope.application.deletion.models import (
    DeleteDbResult,
    DeletionArtifact,
    DeletionObservation,
    DeletionResult,
    DeletionState,
    DeletionStep,
    DeletionStepRecord,
    DeletionStepState,
    DeletionStepView,
)
from syncope.application.deletion.planner import DeletionPlanner
from syncope.application.devices.ports import (
    DeviceRegistryProtocol,
    DeviceTransportProviderProtocol,
)
from syncope.application.dto.devices import DeviceEntry
from syncope.application.playlists.ports import PlaylistReaderFactory
from syncope.application.playlists.sync.writer import PublisherFactory
from syncope.db.unit_of_work import SqlUnitOfWork
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.models import PlaylistId
from syncope.domain.tracks.filters import TrackIdFilter, TrackQuery
from syncope.domain.tracks.models import Track, TrackId

_BLOCKING_WARNINGS = frozenset({"playlist_scope_incomplete", "unsupported_lines_preserved"})

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _Observed:
    state: DeletionStepState
    code: str | None = None
    observation: DeletionObservation | None = None


class DeletionService:
    """Public deletion facade; planning delegates to `DeletionPlanner`."""

    def __init__(
        self,
        uow_factory: Any,
        planner: DeletionPlanner,
        registry: DeviceRegistryProtocol,
        transports: DeviceTransportProviderProtocol,
        reader_factory: PlaylistReaderFactory | None,
        publisher_factory: PublisherFactory | None,
        *,
        hashing: Any = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._planner = planner
        self._registry = registry
        self._transports = transports
        self._reader_factory = reader_factory
        self._publisher_factory = publisher_factory
        self._hashing = hashing

    # ------------------------------------------------------------- planning

    async def plan_omni_track(
        self,
        track_id: TrackId,
        *,
        matched_copies: str | None = None,
        matching_min_score: float | None = None,
        playlist_unsupported: str | None = None,
        allow_offline_playlists: bool = False,
    ) -> DeletionArtifact:
        artifact = cast(
            DeletionArtifact,
            await self._planner.plan_omni_track(
                track_id,
                matched_copies=matched_copies,
                matching_min_score=matching_min_score,
                playlist_unsupported=playlist_unsupported,
                allow_offline_playlists=allow_offline_playlists,
            ),
        )
        await self._save(artifact)
        return artifact

    async def plan_track_device(
        self,
        track_id: TrackId,
        device_id: DeviceId,
        raw_path: str | None = None,
    ) -> DeletionArtifact:
        artifact = cast(DeletionArtifact, await self._planner.plan_track_device(track_id, device_id, raw_path))
        await self._save(artifact)
        return artifact

    async def plan_playlist_device(self, playlist_id: PlaylistId) -> DeletionArtifact:
        artifact = cast(DeletionArtifact, await self._planner.plan_playlist_device(playlist_id))
        await self._save(artifact)
        return artifact

    async def _save(self, artifact: DeletionArtifact) -> None:
        async with self._uow_factory() as uow:
            await uow.deletion.save(artifact)
            await uow.commit()

    # -------------------------------------------------------------- execute

    async def apply(self, plan_id: str, *, confirmed: bool = False, confirm: bool | None = None) -> DeletionResult:
        if confirm is not None:
            confirmed = confirm
        if not confirmed:
            raise DeletionConfirmationRequiredError("deletion apply requires --confirm")
        artifact = await self._load(plan_id)
        if await self._is_started(plan_id):
            raise DeletionPlanStartedError("deletion plan was already started; use inspect or resume")
        await self._verify_artifact(artifact)
        started = await self._start(plan_id)
        if not started:
            raise DeletionPlanStartedError("deletion plan was claimed by another executor")
        return await self._run(artifact, allow_reconcile=False)

    async def resume(self, plan_id: str, *, confirmed: bool = False, confirm: bool | None = None) -> DeletionResult:
        if confirm is not None:
            confirmed = confirm
        if not confirmed:
            raise DeletionConfirmationRequiredError("deletion resume requires --confirm")
        artifact = await self._load(plan_id)
        if not await self._is_started(plan_id):
            raise DeletionPlanNotResumableError("deletion plan has not been started")
        records = await self._records(plan_id)
        if records and all(record.state is DeletionStepState.DONE for record in records):
            raise DeletionPlanNotResumableError("deletion plan is already complete")
        await self._recover(plan_id)
        await self._verify_artifact(artifact, allow_reconcile=True)
        return await self._run(artifact, allow_reconcile=True)

    async def inspect(self, plan_id: str, *, observe: bool = False) -> DeletionResult:
        artifact = await self._load(plan_id)
        records = await self._records(plan_id)
        observations: dict[int, DeletionObservation] = {}
        if observe:
            observations = await self._observe_steps(artifact, records)
        return self._result(artifact, records, observations)

    # -------------------------------------------------------------- DB only

    async def delete_track_db(
        self, track_id: TrackId, *, confirmed: bool = False, confirm: bool | None = None
    ) -> DeleteDbResult:
        if confirm is not None:
            confirmed = confirm
        if not confirmed:
            raise DeletionConfirmationRequiredError("track DB deletion requires confirmation")
        async with self._uow_factory() as uow:
            track = await self._find_track(uow, track_id)
            removed = track is not None and not track.is_deleted
            if removed:
                await uow.deletion.hard_delete_tracks((track_id,))
            await uow.commit()
        return {"kind": "track", "id": track_id.value, "removed": removed}

    async def delete_playlist_db(
        self, playlist_id: PlaylistId, *, confirmed: bool = False, confirm: bool | None = None
    ) -> DeleteDbResult:
        if confirm is not None:
            confirmed = confirm
        if not confirmed:
            raise DeletionConfirmationRequiredError("playlist DB deletion requires confirmation")
        async with self._uow_factory() as uow:
            details = await uow.playlist_reads.get_details(playlist_id)
            removed = details is not None
            if removed:
                await uow.playlists.remove_playlists((playlist_id,))
            await uow.commit()
        return {"kind": "playlist", "id": playlist_id.value, "removed": removed}

    # -------------------------------------------------------------- internals

    async def _load(self, plan_id: str) -> DeletionArtifact:
        async with self._uow_factory() as uow:
            artifact = cast(DeletionArtifact | None, await uow.deletion.load(plan_id))
        if artifact is None:
            raise DeletionPlanNotFoundError(f"unknown deletion plan: {plan_id}")
        return artifact

    async def _is_started(self, plan_id: str) -> bool:
        async with self._uow_factory() as uow:
            return cast(bool, await uow.deletion.is_started(plan_id))

    async def _start(self, plan_id: str) -> bool:
        async with self._uow_factory() as uow:
            started = cast(bool, await uow.deletion.start(plan_id))
            await uow.commit()
            return started

    async def _recover(self, plan_id: str) -> None:
        async with self._uow_factory() as uow:
            await uow.deletion.recover(plan_id, code="executor_lost")
            await uow.commit()

    async def _records(self, plan_id: str) -> tuple[DeletionStepRecord, ...]:
        async with self._uow_factory() as uow:
            return cast(tuple[DeletionStepRecord, ...], await uow.deletion.list_steps(plan_id))

    async def _transition(
        self,
        plan_id: str,
        index: int,
        expected: DeletionStepState,
        updated: DeletionStepState,
        code: str | None = None,
    ) -> None:
        async with self._uow_factory() as uow:
            await uow.deletion.transition(plan_id, index, expected, updated, code)
            await uow.commit()

    async def _verify_artifact(self, artifact: DeletionArtifact, *, allow_reconcile: bool = False) -> None:
        device_fingerprint = self._planner.device_fingerprint_for(artifact)
        if device_fingerprint != artifact.device_fingerprint:
            raise DeletionStalePlanError("device configuration changed since deletion planning")
        if artifact.mode == "omni_track":
            await self._verify_deletion_configuration(artifact)
            await self._verify_owners_exist(artifact)
            await self._preflight_steps(artifact, allow_reconcile=allow_reconcile)
        elif artifact.mode == "track_device":
            await self._verify_owners_exist(artifact)
            await self._preflight_steps(artifact, allow_reconcile=False)
        else:
            await self._verify_playlist_exists(artifact)
            await self._preflight_steps(artifact, allow_reconcile=False)

    async def _verify_deletion_configuration(self, artifact: DeletionArtifact) -> None:
        warnings = set(artifact.warnings)
        purge = "m3u8_purge_disabled" not in warnings
        unsupported_candidates: tuple[str, ...] = (
            ("preserve",) if "unsupported_lines_preserved" in warnings else ("block", "preserve")
        )
        copy_candidates: tuple[str, ...]
        if artifact.matching_fingerprint is None:
            copy_candidates = ("off",)
        elif "matching_sha256_unavailable" in warnings or "matching_sha256_mismatch" in warnings:
            copy_candidates = ("sha256",)
        elif artifact.matches:
            copy_candidates = ("accepted", "sha256")
        else:
            copy_candidates = ("off", "accepted", "sha256")
        offline_candidates = (True,) if "playlist_scope_incomplete" in warnings else (False, True)
        base_minimum = getattr(getattr(self._planner, "_policy", None), "matching_min_score", None)
        if base_minimum is None:
            minimum_candidates: tuple[float | None, ...] = (
                None,
                *tuple(round(index / 100, 2) for index in range(1, 101)),
            )
        else:
            minimum_candidates = (base_minimum,)
        for copies in copy_candidates:
            for minimum in minimum_candidates:
                for unsupported in unsupported_candidates:
                    for offline in offline_candidates:
                        fingerprint = self._planner.deletion_fingerprint_for(
                            copies,
                            minimum,
                            purge,
                            unsupported,
                            offline,
                        )
                        if fingerprint == artifact.deletion_fingerprint:
                            matching = await self._planner.matching_fingerprint_for(artifact, copies, minimum)
                            if matching == artifact.matching_fingerprint:
                                return
        raise DeletionStalePlanError("deletion configuration changed since planning")

    async def _verify_owners_exist(self, artifact: DeletionArtifact) -> None:
        async with self._uow_factory() as uow:
            for track_id, locations in artifact.owners:
                track = await self._find_track(uow, track_id)
                if track is None or track.is_deleted or track.locations is None:
                    raise DeletionStalePlanError(f"deletion owner is missing: {track_id.value}")
                if frozenset(locations) != track.locations:
                    raise DeletionStalePlanError(f"deletion owner locations changed: {track_id.value}")

    async def _verify_playlist_exists(self, artifact: DeletionArtifact) -> None:
        async with self._uow_factory() as uow:
            details = await uow.playlist_reads.get_details(PlaylistId(artifact.selected_id))
        if details is None:
            raise DeletionStalePlanError("playlist target is missing")

    async def _preflight_steps(self, artifact: DeletionArtifact, *, allow_reconcile: bool) -> None:
        records: dict[int, DeletionStepRecord] = {
            record.step_index: record for record in await self._records(artifact.plan_id)
        }
        steps = artifact.steps()
        if set(records) != {step.index for step in steps}:
            raise DeletionStalePlanError("deletion ledger shape changed")
        if not allow_reconcile:
            for pending_record in records.values():
                if pending_record.state is not DeletionStepState.PENDING:
                    raise DeletionPlanStartedError("deletion plan has already started")
        required_devices = self._device_ids_for_steps(artifact)
        async with self._guards(required_devices) as guards:
            for step in steps:
                record: DeletionStepRecord | None = records.get(step.index)
                if record is None:
                    raise DeletionStalePlanError("deletion step is missing from the ledger")
                outcome = await self._inspect_step(artifact, step, guards)
                if record.state is DeletionStepState.DONE:
                    if outcome is None or outcome.observation not in ("absent", "output"):
                        raise DeletionStalePlanError(f"completed deletion step {step.index} is no longer valid")
                    continue
                if record.state is DeletionStepState.PENDING:
                    if outcome is None:
                        raise DeletionStalePlanError(f"deletion step {step.index} cannot be observed")
                    if outcome.observation == "original":
                        continue
                    if outcome.observation == "absent" and self._is_verify_absence(artifact, step):
                        continue
                    raise DeletionStalePlanError(f"deletion step {step.index} is stale before execution")
                if record.state in (DeletionStepState.FAILED, DeletionStepState.UNCERTAIN):
                    if outcome is not None and outcome.observation in ("absent", "output"):
                        await self._transition(
                            artifact.plan_id,
                            step.index,
                            record.state,
                            DeletionStepState.DONE,
                            None,
                        )
                        continue
                    if outcome is None or outcome.observation not in ("original",):
                        raise DeletionStalePlanError(f"deletion step {step.index} cannot be resumed")
                if record.state is DeletionStepState.RUNNING:
                    raise DeletionStalePlanError("deletion step is still running outside a resume")

    @staticmethod
    def _is_verify_absence(artifact: DeletionArtifact, step: DeletionStep) -> bool:
        if step.kind != "unlink":
            return False
        target = next(
            target
            for target in artifact.unlinks
            if target.location.device_id.value == step.device_id and target.location.raw_path == step.path
        )
        return target.expected is None

    async def _run(self, artifact: DeletionArtifact, *, allow_reconcile: bool) -> DeletionResult:
        logger.info("deletion run started plan=%s steps=%d", artifact.plan_id, len(artifact.steps()))
        records_map = {record.step_index: record for record in await self._records(artifact.plan_id)}
        observations: dict[int, DeletionObservation] = {}
        required_devices = self._device_ids_for_steps(artifact)
        async with self._guards(required_devices) as guards:
            for step in artifact.steps():
                record = records_map[step.index]
                if record.state is DeletionStepState.DONE:
                    result = await self._inspect_step(artifact, step, guards)
                    if result is None or result.observation not in ("absent", "output"):
                        raise DeletionStalePlanError(f"completed deletion step {step.index} is no longer valid")
                    observations[step.index] = result.observation
                    continue
                if record.state in (DeletionStepState.FAILED, DeletionStepState.UNCERTAIN):
                    reconcile = await self._inspect_step(artifact, step, guards)
                    if reconcile is not None and reconcile.observation in ("absent", "output"):
                        await self._transition(
                            artifact.plan_id,
                            step.index,
                            record.state,
                            DeletionStepState.DONE,
                            None,
                        )
                        observations[step.index] = reconcile.observation
                        continue
                    if reconcile is None or reconcile.observation != "original":
                        raise DeletionStalePlanError(f"deletion step {step.index} cannot be resumed")
                if record.state is DeletionStepState.RUNNING:
                    await self._transition(
                        artifact.plan_id,
                        step.index,
                        DeletionStepState.RUNNING,
                        DeletionStepState.UNCERTAIN,
                        "executor_lost",
                    )
                    raise DeletionStalePlanError(f"deletion step {step.index} was interrupted; resume explicitly")
                await self._transition(
                    artifact.plan_id,
                    step.index,
                    record.state,
                    DeletionStepState.RUNNING,
                )
                outcome = await self._execute_step(artifact, step, guards)
                observations[step.index] = outcome.observation or "unknown"
                if step.kind != "delete_catalog":
                    await self._transition(
                        artifact.plan_id,
                        step.index,
                        DeletionStepState.RUNNING,
                        outcome.state,
                        outcome.code,
                    )
                if outcome.state is not DeletionStepState.DONE:
                    break
        final_records = await self._records(artifact.plan_id)
        summary = self._result(artifact, final_records, observations)
        logger.info("deletion run finished plan=%s complete=%s", artifact.plan_id, summary["complete"])
        return summary

    async def _execute_step(
        self,
        artifact: DeletionArtifact,
        step: DeletionStep,
        guards: DeletionGuards,
    ) -> GuardOutcome:
        if step.kind == "rewrite_m3u8":
            guard = next(
                guard
                for guard in artifact.playlists
                if guard.original.location.device_id.value == step.device_id
                and guard.original.location.raw_path == step.path
            )
            return await guards.rewrite(guard)
        if step.kind == "unlink":
            target = next(
                target
                for target in artifact.unlinks
                if target.location.device_id.value == step.device_id and target.location.raw_path == step.path
            )
            return await guards.unlink(target)
        return await self._execute_catalog(artifact, step)

    async def _execute_catalog(self, artifact: DeletionArtifact, step: DeletionStep) -> GuardOutcome:
        try:
            async with self._uow_factory() as uow:
                for track_id, locations in artifact.owners:
                    track = await self._find_track(uow, track_id)
                    if track is None or track.is_deleted or track.locations is None:
                        raise DeletionStalePlanError(f"deletion owner is missing: {track_id.value}")
                    if frozenset(locations) != track.locations:
                        raise DeletionStalePlanError(f"deletion owner locations changed: {track_id.value}")
                deleted = await uow.deletion.hard_delete_tracks(tuple(track_id for track_id, _ in artifact.owners))
                if deleted != len(artifact.owners):
                    raise DeletionStalePlanError("catalog deletion did not remove exactly the sealed owners")
                await uow.deletion.transition(
                    artifact.plan_id,
                    step.index,
                    DeletionStepState.RUNNING,
                    DeletionStepState.DONE,
                )
                await uow.commit()
        except DeletionStalePlanError:
            await self._transition(
                artifact.plan_id,
                step.index,
                DeletionStepState.RUNNING,
                DeletionStepState.FAILED,
                "deletion_stale_plan",
            )
            raise
        except Exception:
            await self._transition(
                artifact.plan_id,
                step.index,
                DeletionStepState.RUNNING,
                DeletionStepState.FAILED,
                "deletion_step_failed",
            )
            return GuardOutcome(DeletionStepState.FAILED, "deletion_step_failed")
        return GuardOutcome(DeletionStepState.DONE, None, "absent")

    async def _inspect_step(
        self,
        artifact: DeletionArtifact,
        step: DeletionStep,
        guards: DeletionGuards,
    ) -> _Observed | None:
        if step.kind == "rewrite_m3u8":
            guard = next(
                guard
                for guard in artifact.playlists
                if guard.original.location.device_id.value == step.device_id
                and guard.original.location.raw_path == step.path
            )
            current = await self._read_current(guards, guard.original.location)
            if current is None:
                return _Observed(DeletionStepState.PENDING, None, "absent")
            if hashlib.sha256(current).hexdigest() == guard.original.sha256:
                return _Observed(DeletionStepState.PENDING, None, "original")
            if guard.output is not None and current == guard.output:
                return _Observed(DeletionStepState.DONE, None, "output")
            return _Observed(DeletionStepState.PENDING, None, "divergent")
        if step.kind == "unlink":
            target = next(
                target
                for target in artifact.unlinks
                if target.location.device_id.value == step.device_id and target.location.raw_path == step.path
            )
            evidence = (await guards.observe(target.location.device_id, (target.location,)))[0]
            if evidence is None:
                return _Observed(DeletionStepState.DONE, None, "absent")
            if target.expected is not None and (
                evidence.size == target.expected.size and evidence.modified_at == target.expected.modified_at
            ):
                return _Observed(DeletionStepState.PENDING, None, "original")
            return _Observed(DeletionStepState.PENDING, None, "divergent")
        async with self._uow_factory() as uow:
            existing = [await self._find_track(uow, track_id) for track_id, _ in artifact.owners]
        if all(track is None or track.is_deleted for track in existing):
            return _Observed(DeletionStepState.DONE, None, "absent")
        if all(track is not None and not track.is_deleted for track in existing):
            return _Observed(DeletionStepState.PENDING, None, "original")
        return _Observed(DeletionStepState.PENDING, None, "divergent")

    async def _read_current(self, guards: DeletionGuards, location: DeviceLocation) -> bytes | None:
        evidence = (await guards.observe(location.device_id, (location,)))[0]
        if evidence is None:
            return None
        target, data = await guards.read_guard(location.device_id, location)
        del target
        return data

    async def _observe_steps(
        self,
        artifact: DeletionArtifact,
        records: tuple[DeletionStepRecord, ...],
    ) -> dict[int, DeletionObservation]:
        uncertain = {record.step_index for record in records if record.state is DeletionStepState.UNCERTAIN}
        observations: dict[int, DeletionObservation] = {}
        if not uncertain:
            return observations
        required_devices = self._device_ids_for_steps(artifact, uncertain)
        async with self._guards(required_devices) as guards:
            for step in artifact.steps():
                if step.index not in uncertain:
                    continue
                observed = await self._inspect_step(artifact, step, guards)
                if observed is not None and observed.observation is not None:
                    observations[step.index] = observed.observation
        return observations

    @staticmethod
    def _device_ids_for_steps(artifact: DeletionArtifact, indexes: set[int] | None = None) -> set[DeviceId]:
        return {
            DeviceId(step.device_id)
            for step in artifact.steps()
            if step.device_id is not None and (indexes is None or step.index in indexes)
        }

    @staticmethod
    def _result(
        artifact: DeletionArtifact,
        records: tuple[DeletionStepRecord, ...],
        observations: dict[int, DeletionObservation],
    ) -> DeletionResult:
        by_index = {record.step_index: record for record in records}
        views: list[DeletionStepView] = []
        for step in artifact.steps():
            record = by_index.get(step.index)
            state: DeletionState = "pending" if record is None else record.state.value
            views.append(
                {
                    "index": step.index,
                    "kind": step.kind,
                    "device_id": step.device_id,
                    "path": step.path,
                    "removed_lines": list(step.removed_lines),
                    "state": state,
                    "code": None if record is None else record.code,
                    "observation": observations.get(step.index),
                }
            )
        complete = (
            bool(views)
            and all(view["state"] == "done" for view in views)
            and not (_BLOCKING_WARNINGS & set(artifact.warnings))
        )
        return {
            "plan_id": artifact.plan_id,
            "mode": artifact.mode,
            "selected_id": artifact.selected_id,
            "track_ids": list(artifact.track_ids),
            "matches": list(artifact.matches),
            "warnings": list(artifact.warnings),
            "steps": views,
            "complete": complete,
        }

    @staticmethod
    async def _find_track(uow: SqlUnitOfWork, track_id: TrackId) -> Track | None:
        tracks = await uow.tracks.find(TrackQuery(filters=(TrackIdFilter(track_id),)))
        return next((track for track in tracks.tracks if track.track_id == track_id), None)

    def _guards(self, device_ids: set[DeviceId]) -> _GuardScope:
        return _GuardScope(
            device_ids,
            self._registry,
            self._transports,
            self._reader_factory,
            self._publisher_factory,
            self._hashing,
        )


class _GuardScope:
    """Acquire exact deletion transports and close them after the step pass."""

    def __init__(
        self,
        device_ids: set[DeviceId],
        registry: DeviceRegistryProtocol,
        transports: DeviceTransportProviderProtocol,
        reader_factory: PlaylistReaderFactory | None,
        publisher_factory: PublisherFactory | None,
        hashing: Any,
    ) -> None:
        self._device_ids = device_ids
        self._registry = registry
        self._transports = transports
        self._reader_factory = reader_factory
        self._publisher_factory = publisher_factory
        self._hashing = hashing
        self._leases: list[Any] = []
        self.guards: DeletionGuards | None = None

    async def __aenter__(self) -> DeletionGuards:
        acquired: dict[DeviceId, tuple[DeviceEntry, BaseDevice]] = {}
        try:
            for device_id in sorted(self._device_ids, key=lambda item: item.value):
                entry = self._registry.get(device_id)
                if not entry.enabled or entry.device is None:
                    raise DeletionCoverageUnprovenError(f"device {device_id.value!r} is not runnable")
                reason = self._transports.unavailable_reason(entry)
                if reason is not None:
                    raise DeletionCoverageUnprovenError(f"device {device_id.value!r} is unavailable: {reason}")
                lease = await self._transports.acquire(entry)
                self._leases.append(lease)
                acquired[device_id] = (entry, lease.device)
        except BaseException:
            await self.__aexit__(None, None, None)
            raise
        self.guards = DeletionGuards(
            acquired,
            self._reader_factory,
            self._publisher_factory,
            hashing=self._hashing,
        )
        return self.guards

    async def __aexit__(self, *_args: object) -> None:
        for lease in reversed(self._leases):
            with contextlib.suppress(Exception):
                await lease.aclose()
        self._leases.clear()


__all__ = ["DeletionService"]
