"""Playlist sync apply/inspect orchestration with durable backup barriers.

The executor owns the journal transitions around the physical publisher:
backup + running commit before dispatch, terminal state after verified readback.
Inspection is read-only except for recording observations and exporting backups;
it never publishes, restores or removes audio.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, Self

from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.tasks import TaskId
from syncope.application.evidence import HashingBudget, full_sha256
from syncope.application.playlists.sync.errors import (
    PlaylistPlanInvalidError,
    PlaylistPlanLimitError,
    PlaylistPlanStaleError,
)
from syncope.application.playlists.sync.models import (
    MissingPlaylistTarget,
    PlaylistSyncObservation,
    PlaylistSyncRepositoryProtocol,
    PlaylistSyncStepState,
    PlaylistWrite,
    PlaylistWriteKind,
)
from syncope.application.playlists.sync.reads import PlaylistSyncReads
from syncope.application.playlists.sync.writer import ApplyStepOutcome, PlaylistSyncWriter
from syncope.domain.devices.models import Device, DeviceId, DeviceKind
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.sync.models import FileEvidence

MAX_BACKUP_BYTES = 4 * 1024 * 1024
MAX_PLAN_BACKUP_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class ApplyReport:
    """Result of one apply attempt over a sealed plan."""

    outcomes: tuple[ApplyStepOutcome, ...]
    complete: bool
    failed: int
    uncertain: int
    requires_new_plan: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "outcomes", tuple(self.outcomes))
        if any(type(value) is not int or value < 0 for value in (self.failed, self.uncertain)):
            raise PlaylistPlanInvalidError("apply counters must be non-negative integers")


@dataclass(frozen=True, slots=True)
class InspectObservation:
    """One read-only observation of a stored step target."""

    action_index: int
    observation: PlaylistSyncObservation
    backup_available: bool
    link_state: str | None = None


class PlaylistPairReaderProtocol(Protocol):
    async def load_or_empty(self) -> object: ...


@dataclass(frozen=True, slots=True)
class InspectReport:
    """Read-only inspection result; never a success signal."""

    observations: tuple[InspectObservation, ...]
    exported: tuple[str, ...] = ()


class _PlaylistSyncUoWProtocol(Protocol):
    playlist_sync: PlaylistSyncRepositoryProtocol

    async def __aenter__(self) -> Self: ...

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None: ...

    async def commit(self) -> None: ...


class PlaylistSyncExecutor:
    """Apply and inspect one sealed plan through the durable repository."""

    def __init__(
        self,
        uow_factory: Callable[[], _PlaylistSyncUoWProtocol],
        reads: PlaylistSyncReads,
        writer: PlaylistSyncWriter,
        *,
        pairs_store: PlaylistPairReaderProtocol | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._reads = reads
        self._writer = writer
        self._pairs_store = pairs_store

    async def apply(
        self,
        plan_id: str,
        apply_task_id: TaskId,
        devices: Mapping[DeviceId, tuple[DeviceEntry, BaseDevice]],
        *,
        is_stopping: Callable[[], bool] = lambda: False,
    ) -> ApplyReport:
        """Claim once, persist backups and intents, publish and finish each step."""
        async with self._uow_factory() as uow:
            repository = uow.playlist_sync
            stored = await repository.get(plan_id)
            if stored is None:
                raise PlaylistPlanInvalidError(f"playlist sync plan is missing or unusable: {plan_id!r}")
            plan = stored.plan
            if plan.schema_version == 1:
                raise PlaylistPlanStaleError("schema v1 plans are inspect-only; create a new plan")
            replacement_targets = tuple(
                write.target
                for write in plan.writes
                if write.kind is PlaylistWriteKind.REPLACE and isinstance(write.target, FileEvidence)
            )
            if replacement_targets:
                total = sum(target.size for target in replacement_targets)
                if any(target.size > MAX_BACKUP_BYTES for target in replacement_targets):
                    raise PlaylistPlanLimitError("a playlist backup exceeds the per-action limit")
                if total > MAX_PLAN_BACKUP_BYTES:
                    raise PlaylistPlanLimitError("playlist backups exceed the per-plan limit")
            if stored.apply_task_id is None:
                if not await repository.claim(plan_id, apply_task_id, len(plan.writes)):
                    raise PlaylistPlanInvalidError(f"playlist sync plan is already claimed: {plan_id!r}")
            elif stored.apply_task_id != apply_task_id:
                raise PlaylistPlanInvalidError(f"playlist sync plan is already claimed: {plan_id!r}")
            await uow.commit()

        async def on_start(index: int, write: PlaylistWrite, original: bytes | None) -> None:
            digest = None if original is None else hashlib.sha256(original).hexdigest()
            async with self._uow_factory() as uow:
                repository = uow.playlist_sync
                await repository.start(plan_id, index, original, digest)
                await uow.commit()

        async def on_finish(index: int, outcome: ApplyStepOutcome) -> None:
            async with self._uow_factory() as uow:
                repository = uow.playlist_sync
                await repository.finish(plan_id, index, outcome.state, outcome.code)
                if outcome.observation is not None:
                    await repository.record_observation(plan_id, index, outcome.observation)
                await uow.commit()

        outcomes = await self._writer.apply(
            plan,
            devices,
            is_stopping=is_stopping,
            on_start=on_start,
            on_finish=on_finish,
        )
        failed = sum(1 for outcome in outcomes if outcome.state is PlaylistSyncStepState.FAILED)
        uncertain = sum(1 for outcome in outcomes if outcome.state is PlaylistSyncStepState.UNCERTAIN)
        complete = len(outcomes) == len(plan.writes) and all(
            outcome.state is PlaylistSyncStepState.DONE for outcome in outcomes
        )
        requires_new_plan = len(outcomes) != len(plan.writes) or any(
            outcome.state is not PlaylistSyncStepState.DONE for outcome in outcomes
        )
        return ApplyReport(
            outcomes=outcomes,
            complete=complete,
            failed=failed,
            uncertain=uncertain,
            requires_new_plan=requires_new_plan,
        )

    async def inspect(
        self,
        plan_id: str,
        devices: Mapping[DeviceId, tuple[DeviceEntry, BaseDevice]],
        *,
        backup_dir: Path | None = None,
        hashing: HashingBudget | None = None,
    ) -> InspectReport:
        """Compare current targets with original/published digests; no writes to devices."""
        if backup_dir is not None:
            self._validate_backup_dir(backup_dir, devices)
        budget = hashing if hashing is not None else HashingBudget()
        async with self._uow_factory() as uow:
            repository = uow.playlist_sync
            stored = await repository.get(plan_id)
            if stored is None:
                raise PlaylistPlanInvalidError(f"playlist sync plan is missing or unusable: {plan_id!r}")
            plan = stored.plan
            writes = tuple(
                sorted(plan.writes, key=lambda write: (write.pair_id, write.target.location.device_id.value))
            )
            observations: list[InspectObservation] = []
            exported: list[str] = []
            pair_snapshot = None if self._pairs_store is None else await self._pairs_store.load_or_empty()
            for index, write in enumerate(writes):
                found = devices.get(write.target.location.device_id)
                if found is None or found[0].device is None:
                    observation = PlaylistSyncObservation.UNKNOWN
                else:
                    observation = await self._observe_target(write, found[0].device, found[1], budget)
                await repository.record_observation(plan_id, index, observation)
                backup = await repository.get_backup(plan_id, index)
                if backup_dir is not None and backup is not None:
                    exported.append(self._export_backup(backup_dir, plan_id, index, backup))
                link_state: str | None = None
                if write.kind is PlaylistWriteKind.CREATE:
                    if write.link is None:
                        link_state = "not_required"
                    elif pair_snapshot is None:
                        link_state = "unknown"
                    else:
                        refs = getattr(pair_snapshot, "pairs", ())
                        found = next((pair for pair in refs if pair.id == write.link.desired.id), None)
                        link_state = "saved" if found == write.link.desired else "missing"
                observations.append(
                    InspectObservation(
                        action_index=index,
                        observation=observation,
                        backup_available=backup is not None,
                        link_state=link_state,
                    )
                )
            await uow.commit()
        return InspectReport(observations=tuple(observations), exported=tuple(exported))

    async def _observe_target(
        self,
        write: PlaylistWrite,
        device: Device,
        transport: BaseDevice,
        budget: HashingBudget,
    ) -> PlaylistSyncObservation:
        current = await self._reads.observe_file(device, transport, write.target.location)
        if current is None:
            return PlaylistSyncObservation.ABSENT
        try:
            digest = await full_sha256(
                transport,
                device,
                write.target.location,
                size=current.size,
                modified_at=current.modified_at,
                budget=budget,
            )
        except Exception:
            return PlaylistSyncObservation.UNKNOWN
        if digest == write.output_sha256:
            return PlaylistSyncObservation.PUBLISHED
        if isinstance(write.target, MissingPlaylistTarget):
            return PlaylistSyncObservation.DIVERGENT
        if digest == write.target.sha256:
            return PlaylistSyncObservation.ORIGINAL
        return PlaylistSyncObservation.DIVERGENT

    @staticmethod
    def _validate_backup_dir(backup_dir: Path, devices: Mapping[DeviceId, tuple[DeviceEntry, BaseDevice]]) -> None:
        if not backup_dir.is_absolute() or not backup_dir.is_dir() or backup_dir.is_symlink():
            raise PlaylistPlanInvalidError("backup directory must be an existing absolute directory")
        resolved = backup_dir.resolve()
        for entry, _transport in devices.values():
            device = entry.device
            if device is None or device.kind is not DeviceKind.WINDOWS:
                continue
            for root in device.roots:
                try:
                    root_path = Path(root.raw).resolve()
                except OSError:
                    continue
                if resolved == root_path or root_path in resolved.parents:
                    raise PlaylistPlanInvalidError("backup directory must be outside every managed Windows root")

    @staticmethod
    def _export_backup(backup_dir: Path, plan_id: str, index: int, backup: bytes) -> str:
        target = backup_dir / f"{plan_id}-{index}.m3u8"
        try:
            with target.open("xb") as stream:
                stream.write(backup)
                stream.flush()
        except FileExistsError as exc:
            raise PlaylistPlanInvalidError(f"backup export already exists: {target.name}") from exc
        except OSError as exc:
            raise PlaylistPlanInvalidError(f"backup export failed: {exc}") from exc
        return str(target)


__all__ = [
    "ApplyReport",
    "InspectObservation",
    "InspectReport",
    "PlaylistSyncExecutor",
]
