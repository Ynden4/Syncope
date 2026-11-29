"""Guarded playlist publication and apply sequencing.

Every pair is rechecked from both sealed inputs and all target capabilities are
probed before the first replacement. A conditional same-directory atomic
replacement is followed by a fresh independent read and digest check. A real
failure stops the run; capability-blocked pairs stay pending and do not prevent
independent pairs from running. No temporary artifact, audio copy/move/delete
or fallback overwrite is allowed.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

from syncope.application.dto.devices import DeviceEntry
from syncope.application.playlists.sync.models import (
    FrozenPlaylistPlan,
    PlaylistPlanInvalidError,
    PlaylistPlanStaleError,
    PlaylistSyncObservation,
    PlaylistSyncStepState,
    PlaylistWrite,
)
from syncope.application.playlists.sync.reads import PlaylistSyncReads
from syncope.application.sync.evidence import HashingBudget
from syncope.domain.devices.models import Device, DeviceId
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.publish import (
    PlaylistPublishRejected,
    PlaylistPublishUncertain,
    PlaylistReplaceRequest,
)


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


type PublisherFactory = Callable[[Device, BaseDevice], PlaylistReplacePublisherProtocol]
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
        """Verify inputs and capabilities, then publish independent pairs."""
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
            if pair.left is None or pair.right is None:
                return await self._fail_all(writes, "playlist_plan_stale", on_finish)
            for fact in (pair.left, pair.right):
                _device_entry, device, transport = self._device(devices, fact.location.device_id)
                if not await self._reads.verify_playlist_fact(
                    fact,
                    device,
                    transport,
                    hashing=budget,
                ):
                    return await self._fail_all(writes, "playlist_plan_stale", on_finish)

        for pair in plan.pairs:
            if pair.pair_id not in writable_pairs:
                continue
            for guard in pair.audio_guards:
                _device_entry, device, transport = self._device(devices, guard.fact.location.device_id)
                if not await self._reads.verify_audio_guard(guard, device, transport, hashing=budget):
                    return await self._fail_all(writes, "playlist_plan_stale", on_finish)
        for write in writes:
            _device_entry, device, transport = self._device(devices, write.target.location.device_id)
            if not await self._reads.verify_playlist_fact(
                write.target,
                device,
                transport,
                hashing=budget,
            ):
                return await self._fail_all(writes, "playlist_plan_stale", on_finish)

        publishers: dict[DeviceId, PlaylistReplacePublisherProtocol] = {}
        capabilities: list[bool] = []
        for write in writes:
            device_id = write.target.location.device_id
            publisher = publishers.get(device_id)
            if publisher is None:
                _device_entry, device, transport = self._device(devices, device_id)
                publisher = self._publisher_factory(device, transport)
                publishers[device_id] = publisher
            capabilities.append(await publisher.supports(write.target.location))

        blocked_pairs = {write.pair_id for index, write in enumerate(writes) if not capabilities[index]}
        outcomes: list[ApplyStepOutcome | None] = [None] * len(writes)
        for index, write in enumerate(writes):
            if write.pair_id in blocked_pairs:
                outcome = ApplyStepOutcome(
                    index,
                    PlaylistSyncStepState.PENDING,
                    "replace_unavailable",
                    None,
                )
                outcomes[index] = outcome
                if on_finish is not None:
                    await on_finish(index, outcome)

        done_pairs: set[str] = set()
        last_done_write: dict[str, PlaylistWrite] = {}
        failed = False
        for index, write in enumerate(writes):
            if outcomes[index] is not None:
                continue
            if is_stopping():
                break
            if write.pair_id in done_pairs and not await self._verify_published(
                last_done_write[write.pair_id], devices
            ):
                raise PlaylistPlanStaleError(f"playlist {write.pair_id!r} changed after its first planned write")
            outcome = await self._apply_one(index, write, publishers, devices, on_start, on_finish)
            outcomes[index] = outcome
            if on_finish is not None:
                await on_finish(index, outcome)
            if outcome.state is not PlaylistSyncStepState.DONE:
                failed = True
                break
            done_pairs.add(write.pair_id)
            last_done_write[write.pair_id] = write

        if not failed:
            for index, write in enumerate(writes):
                post_outcome = outcomes[index]
                if (
                    post_outcome is not None
                    and post_outcome.state is PlaylistSyncStepState.DONE
                    and not await self._verify_published(write, devices)
                ):
                    raise PlaylistPlanStaleError(f"playlist postcheck failed for {write.pair_id!r}")
            for pair in plan.pairs:
                if pair.pair_id not in done_pairs:
                    continue
                for guard in pair.audio_guards:
                    _device_entry, device, transport = self._device(devices, guard.fact.location.device_id)
                    if not await self._reads.verify_audio_guard(guard, device, transport, hashing=budget):
                        raise PlaylistPlanStaleError(f"playlist audio postcheck failed for {pair.pair_id!r}")
        return tuple(outcome for outcome in outcomes if outcome is not None)

    async def _verify_published(
        self,
        write: PlaylistWrite,
        devices: Mapping[DeviceId, tuple[DeviceEntry, BaseDevice]],
    ) -> bool:
        device_entry, device, transport = self._device(devices, write.target.location.device_id)
        current = await self._reads.observe_file(device, transport, write.target.location)
        if current is None or current.size != len(write.output_utf8.encode("utf-8")):
            return False
        try:
            data = await self._reads.read_playlist_bytes(
                device_entry,
                transport,
                write.target.location,
                FilePrecondition(size=current.size, modified_at=current.modified_at),
                max_bytes=max(current.size, 1),
            )
        except Exception:
            return False
        return data == write.output_utf8.encode("utf-8")

    async def _apply_one(
        self,
        index: int,
        write: PlaylistWrite,
        publishers: Mapping[DeviceId, PlaylistReplacePublisherProtocol],
        devices: Mapping[DeviceId, tuple[DeviceEntry, BaseDevice]],
        on_start: StartCallback | None,
        on_finish: FinishCallback | None,
    ) -> ApplyStepOutcome:
        device_entry, device, transport = self._device(devices, write.target.location.device_id)
        publisher = publishers.get(device.device_id)
        if publisher is None:
            raise PlaylistPlanInvalidError(f"no publisher for playlist device {device.device_id.value!r}")
        if write.target.sha256 is None:
            return ApplyStepOutcome(index, PlaylistSyncStepState.FAILED, "playlist_plan_stale", None)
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
            return ApplyStepOutcome(index, PlaylistSyncStepState.FAILED, "playlist_plan_stale", None)
        if len(original) != write.target.size or hashlib.sha256(original).hexdigest() != write.target.sha256:
            return ApplyStepOutcome(index, PlaylistSyncStepState.FAILED, "playlist_plan_stale", None)
        if on_start is not None:
            await on_start(index, write, original)

        try:
            await publisher.replace(request)
        except asyncio.CancelledError:
            outcome = ApplyStepOutcome(
                index,
                PlaylistSyncStepState.UNCERTAIN,
                "playlist_publish_uncertain",
                None,
            )
            if on_finish is not None:
                await on_finish(index, outcome)
            raise
        except PlaylistPublishUncertain:
            return ApplyStepOutcome(index, PlaylistSyncStepState.UNCERTAIN, "playlist_publish_uncertain", None)
        except PlaylistPublishRejected:
            return ApplyStepOutcome(index, PlaylistSyncStepState.FAILED, "playlist_publish_failed", None)
        except Exception:
            return ApplyStepOutcome(index, PlaylistSyncStepState.FAILED, "playlist_publish_failed", None)

        current = await self._reads.observe_file(device, transport, write.target.location)
        if current is None:
            return ApplyStepOutcome(
                index,
                PlaylistSyncStepState.FAILED,
                "playlist_postcheck_failed",
                PlaylistSyncObservation.ABSENT,
            )
        if current.size != len(request.output):
            return ApplyStepOutcome(
                index,
                PlaylistSyncStepState.FAILED,
                "playlist_postcheck_failed",
                PlaylistSyncObservation.DIVERGENT,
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
            return ApplyStepOutcome(
                index,
                PlaylistSyncStepState.FAILED,
                "playlist_postcheck_failed",
                PlaylistSyncObservation.UNKNOWN,
            )
        if data != request.output:
            return ApplyStepOutcome(
                index,
                PlaylistSyncStepState.FAILED,
                "playlist_postcheck_failed",
                PlaylistSyncObservation.DIVERGENT,
            )
        return ApplyStepOutcome(
            index,
            PlaylistSyncStepState.DONE,
            None,
            PlaylistSyncObservation.PUBLISHED,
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
    async def _fail_all(
        writes: tuple[PlaylistWrite, ...],
        code: str,
        on_finish: FinishCallback | None,
    ) -> tuple[ApplyStepOutcome, ...]:
        outcomes = tuple(
            ApplyStepOutcome(index, PlaylistSyncStepState.FAILED, code, None) for index, _write in enumerate(writes)
        )
        if on_finish is not None:
            for outcome in outcomes:
                await on_finish(outcome.action_index, outcome)
        return outcomes


__all__ = [
    "ApplyStepOutcome",
    "PlaylistReplacePublisherProtocol",
    "PlaylistSyncWriter",
    "PublisherFactory",
]
