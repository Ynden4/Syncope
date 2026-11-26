"""Automatic playlist pair discovery orchestration and explicit YAML save.

Discovery lists catalog headers, verifies the actual playlist bytes and saves
only unambiguous, mutually-top proposals. Existing pair rows reserve every
physical side they mention, so a dry run never mutates a device or the pair
file and `--save` only appends eligible auto rows without touching manual,
master or disabled records.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from syncope.application.devices.ports import DeviceRegistryProtocol, DeviceTransportProviderProtocol
from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.playlists import PlaylistHeader
from syncope.application.errors import DeviceDisabledError, InvalidRequestError, UnknownDeviceError
from syncope.application.playlists.discovery import (
    DiscoveryLimitError,
    PlaylistCandidate,
    PlaylistPairProposal,
    score_playlist_pairs,
)
from syncope.application.playlists.sync_reads import (
    PlaylistCopy,
    PlaylistReadBudget,
    PlaylistSyncReadError,
    PlaylistSyncReads,
)
from syncope.config.pairs import (
    PlaylistMatchKind,
    PlaylistPairConfig,
    PlaylistPairsConfig,
    PlaylistPairSource,
    PlaylistRefConfig,
    infer_device_kind,
)
from syncope.domain.devices.models import DeviceId, DeviceKind, path_key
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.playlists.paths import resolve_playlist_entry
from syncope.exceptions import DomainError


class PlaylistPairStoreProtocol(Protocol):
    async def load_or_empty(self) -> PlaylistPairsConfig: ...

    async def merge_auto(
        self,
        detected: Sequence[PlaylistPairConfig],
        *,
        complete: bool = True,
    ) -> PlaylistPairsConfig: ...


class PlaylistDiscoveryError(InvalidRequestError):
    """Discovery request or save snapshot is invalid."""


@dataclass(frozen=True, slots=True)
class DiscoveryReport:
    """One discovery run's proposals and saved-row count."""

    proposals: tuple[PlaylistPairProposal, ...]
    saved_count: int
    complete: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "proposals", tuple(self.proposals))
        if type(self.saved_count) is not int or self.saved_count < 0:
            raise ValueError("saved_count must be a non-negative integer")
        if type(self.complete) is not bool:
            raise ValueError("complete must be a boolean")


def _reserved_sides(
    snapshot: PlaylistPairsConfig,
    registry: DeviceRegistryProtocol,
) -> set[tuple[str, str]]:
    reserved: set[tuple[str, str]] = set()
    for pair in snapshot.pairs:
        for device_id, ref in pair.refs.items():
            try:
                entry = registry.get(DeviceId(device_id))
            except UnknownDeviceError:
                entry = None
            if entry is not None and entry.device is not None:
                try:
                    location = DeviceLocation(device_id=DeviceId(device_id), raw_path=ref.path)
                    resolved = resolve_playlist_entry(ref.path, device=entry.device, playlist_location=location)
                except DomainError:
                    kind = infer_device_kind(ref.path)
                    reserved.add((device_id, path_key(kind, ref.path)))
                else:
                    reserved.add((resolved.device_id.value, location_keys(resolved).path_key))
            else:
                kind = infer_device_kind(ref.path)
                reserved.add((device_id, path_key(kind, ref.path)))
    return reserved


def _row_for(proposal: PlaylistPairProposal, left_kind: DeviceKind) -> PlaylistPairConfig:
    windows_candidate = proposal.left if left_kind is DeviceKind.WINDOWS else proposal.right
    refs = {
        proposal.left.device_id.value: PlaylistRefConfig(
            playlist_id=None if proposal.left.playlist_id is None else proposal.left.playlist_id.value,
            path=proposal.left.location.raw_path,
            name=proposal.left.name,
        ),
        proposal.right.device_id.value: PlaylistRefConfig(
            playlist_id=None if proposal.right.playlist_id is None else proposal.right.playlist_id.value,
            path=proposal.right.location.raw_path,
            name=proposal.right.name,
        ),
    }
    return PlaylistPairConfig(
        id=proposal.pair_id,
        name=windows_candidate.name,
        source=PlaylistPairSource.AUTO,
        confidence=proposal.score_bps / 10_000,
        matched_by=PlaylistMatchKind.NAME if proposal.matched_by == "name" else PlaylistMatchKind.CONTENT,
        master=None,
        enabled=True,
        refs=refs,
    )


class PlaylistPairDiscovery:
    """Orchestrate one automatic discovery run for two selected devices."""

    def __init__(
        self,
        reads: PlaylistSyncReads,
        registry: DeviceRegistryProtocol,
        provider: DeviceTransportProviderProtocol,
        pairs_store: PlaylistPairStoreProtocol,
    ) -> None:
        self._reads = reads
        self._registry = registry
        self._provider = provider
        self._pairs_store = pairs_store

    async def discover(self, left: DeviceId, right: DeviceId, *, save: bool) -> DiscoveryReport:
        """Discover proposals between two devices and optionally save eligible rows."""
        if left == right:
            raise PlaylistDiscoveryError("discovery requires two different devices")
        left_entry = self._registry.get(left)
        right_entry = self._registry.get(right)
        if not left_entry.enabled:
            raise DeviceDisabledError(f"device {left.value!r} is disabled")
        if not right_entry.enabled:
            raise DeviceDisabledError(f"device {right.value!r} is disabled")
        if left_entry.kind is right_entry.kind:
            raise PlaylistDiscoveryError("discovery requires devices of opposite kinds")
        if left_entry.device is None or right_entry.device is None:
            raise PlaylistDiscoveryError("selected device has no usable descriptor")
        left_reason = self._provider.unavailable_reason(left_entry)
        if left_reason is not None:
            raise PlaylistDiscoveryError(left_reason)
        right_reason = self._provider.unavailable_reason(right_entry)
        if right_reason is not None:
            raise PlaylistDiscoveryError(right_reason)

        snapshot = await self._pairs_store.load_or_empty()
        reserved = _reserved_sides(snapshot, self._registry)

        left_lease = await self._provider.acquire(left_entry)
        try:
            right_lease = await self._provider.acquire(right_entry)
        except BaseException:
            await left_lease.aclose()
            raise
        budget = PlaylistReadBudget()
        try:
            left_headers = await self._reads.list_headers(left)
            right_headers = await self._reads.list_headers(right)
            left_candidates, left_complete = await self._candidates(
                left_entry,
                left_lease.device,
                left_headers,
                reserved,
                budget,
            )
            right_candidates, right_complete = await self._candidates(
                right_entry,
                right_lease.device,
                right_headers,
                reserved,
                budget,
            )
        finally:
            await right_lease.aclose()
            await left_lease.aclose()

        proposals = score_playlist_pairs(left_candidates, right_candidates)
        eligible = tuple(proposal for proposal in proposals if proposal.status == "eligible")
        rows = tuple(sorted((_row_for(proposal, left_entry.kind) for proposal in eligible), key=lambda row: row.id))
        if save and rows:
            self._validate_save_snapshot(snapshot, rows, reserved)
            await self._pairs_store.merge_auto(rows, complete=False)
        return DiscoveryReport(
            proposals=proposals,
            saved_count=len(rows) if save else 0,
            complete=left_complete and right_complete,
        )

    async def _candidates(
        self,
        entry: DeviceEntry,
        transport: BaseDevice,
        headers: Sequence[PlaylistHeader],
        reserved: set[tuple[str, str]],
        budget: PlaylistReadBudget,
    ) -> tuple[tuple[PlaylistCandidate, ...], bool]:
        candidates: list[PlaylistCandidate] = []
        complete = True
        for header in headers:
            try:
                key = (header.device_id.value, path_key(entry.kind, header.raw_path))
            except DomainError:
                complete = False
                continue
            if key in reserved:
                continue
            try:
                location = DeviceLocation(device_id=header.device_id, raw_path=header.raw_path)
            except DomainError:
                complete = False
                continue
            copy: PlaylistCopy | None = None
            try:
                copy = await self._reads.read_copy(entry, transport, location, budget=budget)
            except DiscoveryLimitError:
                raise
            except PlaylistSyncReadError:
                complete = False
            except Exception:
                complete = False
            if copy is None:
                candidates.append(
                    PlaylistCandidate(
                        device_id=header.device_id,
                        location=location,
                        name=header.name,
                        playlist_id=header.playlist_id,
                        verified=False,
                    )
                )
                continue
            candidates.append(
                PlaylistCandidate(
                    device_id=header.device_id,
                    location=location,
                    name=header.name,
                    playlist_id=header.playlist_id,
                    identities=copy.identities,
                    complete=copy.identities_complete,
                    verified=True,
                )
            )
        return tuple(candidates), complete

    @staticmethod
    def _validate_save_snapshot(
        snapshot: PlaylistPairsConfig,
        rows: Sequence[PlaylistPairConfig],
        existing_keys: set[tuple[str, str]],
    ) -> None:
        existing_ids = {pair.id for pair in snapshot.pairs}
        seen_ids: set[str] = set()
        seen_keys: set[tuple[str, str]] = set()
        for row in rows:
            if row.id in existing_ids or row.id in seen_ids:
                raise PlaylistDiscoveryError(f"playlist pair id already exists: {row.id!r}")
            seen_ids.add(row.id)
            for device_id, ref in row.refs.items():
                kind = infer_device_kind(ref.path)
                key = (device_id, path_key(kind, ref.path))
                if key in existing_keys or key in seen_keys:
                    raise PlaylistDiscoveryError(f"playlist path is already reserved: {ref.path!r}")
                seen_keys.add(key)


__all__ = [
    "DiscoveryReport",
    "PlaylistDiscoveryError",
    "PlaylistPairDiscovery",
    "PlaylistPairStoreProtocol",
]
