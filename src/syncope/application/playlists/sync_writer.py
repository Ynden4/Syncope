"""Guarded playlist publication and apply sequencing.

Every action rechecks the sealed audio guards and exact target playlist before
the first replacement. A conditional same-directory atomic replacement is
followed by a fresh independent read and digest check. The first failure stops
the run; no temporary artifact, audio copy/move/delete or fallback overwrite is
allowed. Capability-blocked and preflight-blocked steps stay pending.
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

from syncope.application.dto.devices import DeviceEntry
from syncope.application.playlists.sync_models import (
    FrozenPlaylistPlan,
    PlaylistPlanInvalidError,
    PlaylistPublishRejected,
    PlaylistPublishUncertain,
    PlaylistReplaceRequest,
    PlaylistSyncObservation,
    PlaylistSyncStepState,
    PlaylistWrite,
)
from syncope.application.playlists.sync_reads import PlaylistSyncReads
from syncope.application.sync.evidence import HashingBudget
from syncope.domain.devices.models import Device, DeviceId
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation


@dataclass(frozen=True, slots=True)
class ApplyStepOutcome:
    """One attempted write step and its durable result."""

    action_index: int
    state: PlaylistSyncStepState
    code: str | None
    observation: PlaylistSyncObservation | None

    def __post_init__(self) -> None:
        if type(self.action_index) is not int or self.action_index < 0:
            raise PlaylistPlanInvalidError("apply step index must be a non-negative integer")
        if not isinstance(self.state, PlaylistSyncStepState):
            raise PlaylistPlanInvalidError("apply step state must be a PlaylistSyncStepState")
        if self.code is not None and (not isinstance(self.code, str) or not self.code):
            raise PlaylistPlanInvalidError("apply step code must be non-empty or None")


class PlaylistReplacePublisherProtocol(Protocol):
    """Narrow raw publisher used by the writer; no terminal escaping on the wire."""

    async def supports(self, location: DeviceLocation) -> bool:
        raise NotImplementedError

    async def replace(self, request: PlaylistReplaceRequest) -> None:
        raise NotImplementedError


type PublisherFactory = Callable[[Device], PlaylistReplacePublisherProtocol]
type StartCallback = Callable[[int, PlaylistWrite, bytes], Awaitable[None]]
type FinishCallback = Callable[[int, ApplyStepOutcome], Awaitable[None]]


class PlaylistSyncWriter:
    """Apply a sealed plan with preflight guards and post-write verification."""

    def __init__(
        self,
        reads: PlaylistSyncReads,
        publisher_factory: PublisherFactory,
    ) -> None:
        self._reads = reads
        self._publisher_factory = publisher_factory

    async def apply(
        self,
        plan: FrozenPlaylistPlan,
        devices: Mapping[DeviceId, tuple[DeviceEntry, BaseDevice]],
        *,
        is_stopping: Callable[[], bool] = lambda: False,
        hashing: HashingBudget | None = None,
        on_start: StartCallback | None = None,
        on_finish: FinishCallback | None = None,
    ) -> tuple[ApplyStepOutcome, ...]:
        """Verify guards, then publish writes in plan order; stop on first failure."""
        if type(plan) is not FrozenPlaylistPlan:
            raise PlaylistPlanInvalidError("apply requires a FrozenPlaylistPlan")
        writes = tuple(sorted(plan.writes, key=lambda write: (write.pair_id, write.target.location.device_id.value)))
        if not writes:
            return ()
        budget = hashing if hashing is not None else HashingBudget()
        writable_pairs = {write.pair_id for write in writes}

        for pair in plan.pairs:
            if pair.pair_id not in writable_pairs:
                continue
            for guard in pair.audio_guards:
                _device_entry, device, transport = self._device(devices, guard.fact.location.device_id)
                if not await self._reads.verify_audio_guard(guard, device, transport, hashing=budget):
                    return self._fail_all(writes, "playlist_plan_stale")
        for write in writes:
            _device_entry, device, transport = self._device(devices, write.target.location.device_id)
            if not await self._reads.verify_playlist_fact(
                write.target,
                device,
                transport,
                hashing=budget,
            ):
                return self._fail_all(writes, "playlist_plan_stale")

        outcomes: list[ApplyStepOutcome] = []
        for index, write in enumerate(writes):
            if is_stopping():
                break
            outcome, started = await self._apply_one(index, write, devices, on_start)
            outcomes.append(outcome)
            if started and on_finish is not None:
                await on_finish(index, outcome)
            if outcome.state is not PlaylistSyncStepState.DONE:
                break
        return tuple(outcomes)

    async def _apply_one(
        self,
        index: int,
        write: PlaylistWrite,
        devices: Mapping[DeviceId, tuple[DeviceEntry, BaseDevice]],
        on_start: StartCallback | None,
    ) -> tuple[ApplyStepOutcome, bool]:
        device_entry, device, transport = self._device(devices, write.target.location.device_id)
        publisher = self._publisher_factory(device)
        if not await publisher.supports(write.target.location):
            return ApplyStepOutcome(index, PlaylistSyncStepState.FAILED, "replace_unavailable", None), False
        if write.target.sha256 is None:
            return ApplyStepOutcome(index, PlaylistSyncStepState.FAILED, "playlist_plan_stale", None), False
        request = PlaylistReplaceRequest(
            location=write.target.location,
            expected=FilePrecondition(size=write.target.size, modified_at=write.target.modified_at),
            original_sha256=write.target.sha256,
            output=write.output_utf8.encode("utf-8"),
            output_sha256=write.output_sha256,
        )
        try:
            original = await self._reads.read_playlist_bytes(
                device_entry,
                transport,
                write.target.location,
                request.expected,
                max_bytes=max(write.target.size, 1),
            )
        except Exception:
            return ApplyStepOutcome(index, PlaylistSyncStepState.FAILED, "playlist_plan_stale", None), False
        if len(original) != write.target.size or hashlib.sha256(original).hexdigest() != write.target.sha256:
            return ApplyStepOutcome(index, PlaylistSyncStepState.FAILED, "playlist_plan_stale", None), False
        if on_start is not None:
            await on_start(index, write, original)

        try:
            await publisher.replace(request)
        except PlaylistPublishUncertain:
            return ApplyStepOutcome(index, PlaylistSyncStepState.UNCERTAIN, "playlist_publish_uncertain", None), True
        except PlaylistPublishRejected:
            return ApplyStepOutcome(index, PlaylistSyncStepState.FAILED, "playlist_publish_failed", None), True
        except Exception:
            return ApplyStepOutcome(index, PlaylistSyncStepState.FAILED, "playlist_publish_failed", None), True

        current = await self._reads.observe_file(device, transport, write.target.location)
        if current is None:
            return (
                ApplyStepOutcome(
                    index,
                    PlaylistSyncStepState.FAILED,
                    "playlist_postcheck_failed",
                    PlaylistSyncObservation.ABSENT,
                ),
                True,
            )
        if current.size != len(request.output):
            return (
                ApplyStepOutcome(
                    index,
                    PlaylistSyncStepState.FAILED,
                    "playlist_postcheck_failed",
                    PlaylistSyncObservation.DIVERGENT,
                ),
                True,
            )
        try:
            data = await self._reads.read_playlist_bytes(
                device_entry,
                transport,
                write.target.location,
                FilePrecondition(size=current.size, modified_at=current.modified_at),
                max_bytes=max(len(request.output), 1),
            )
        except Exception:
            return (
                ApplyStepOutcome(
                    index,
                    PlaylistSyncStepState.FAILED,
                    "playlist_postcheck_failed",
                    PlaylistSyncObservation.UNKNOWN,
                ),
                True,
            )
        if data != request.output:
            return (
                ApplyStepOutcome(
                    index,
                    PlaylistSyncStepState.FAILED,
                    "playlist_postcheck_failed",
                    PlaylistSyncObservation.DIVERGENT,
                ),
                True,
            )
        return (
            ApplyStepOutcome(index, PlaylistSyncStepState.DONE, None, PlaylistSyncObservation.PUBLISHED),
            True,
        )

    @staticmethod
    def _device(
        devices: Mapping[DeviceId, tuple[DeviceEntry, BaseDevice]],
        device_id: DeviceId,
    ) -> tuple[DeviceEntry, Device, BaseDevice]:
        found = devices.get(device_id)
        if found is None or found[0].device is None:
            raise PlaylistPlanInvalidError(f"no transport for playlist device {device_id.value!r}")
        return found[0], found[0].device, found[1]

    @staticmethod
    def _fail_all(writes: tuple[PlaylistWrite, ...], code: str) -> tuple[ApplyStepOutcome, ...]:
        return tuple(
            ApplyStepOutcome(index, PlaylistSyncStepState.FAILED, code, None)
            for index, _write in enumerate(writes)
        )


__all__ = [
    "ApplyStepOutcome",
    "PlaylistReplacePublisherProtocol",
    "PlaylistSyncWriter",
    "PublisherFactory",
]
