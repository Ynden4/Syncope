"""Cleanup policy for playlist lines absent on both paired devices.

A missing-entry decision is only made from exact targeted evidence inside an
explicit scope of mirrored track roots. Any ambiguity, unavailable root,
transport error or failed observation keeps the line and preserves the current
blocking behavior; absence is never inferred from a partial snapshot.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from syncope.application.dto.devices import DeviceEntry
from syncope.application.evidence import TransportEvidenceReader
from syncope.application.playlists.sync.errors import InvalidPlaylistSyncPlanError
from syncope.application.settings.enums import MissingEntriesMode
from syncope.domain.devices.models import DeviceRoot, RootRole, device_path
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.paths.models import DeviceLocation, location_keys


class MissingEntryDecision(StrEnum):
    """Effective action for one playlist line absent on all paired sides."""

    KEEP = "keep"
    REPORT = "report"
    REMOVE = "remove"


@dataclass(frozen=True, slots=True)
class MissingSide:
    """One device transport bound to one mirrored track root of a scope."""

    entry: DeviceEntry
    transport: BaseDevice
    root: DeviceRoot

    def __post_init__(self) -> None:
        if self.entry.device is None:
            raise InvalidPlaylistSyncPlanError("a missing-entry side requires a validated device descriptor")
        if self.transport.device_id != self.entry.device_id:
            raise InvalidPlaylistSyncPlanError("a missing-entry transport belongs to another device")
        if self.root not in self.entry.device.roots:
            raise InvalidPlaylistSyncPlanError("a missing-entry root is not configured on its device")
        if RootRole.TRACKS not in self.root.roles:
            raise InvalidPlaylistSyncPlanError("a missing-entry root must have the tracks role")


@dataclass(frozen=True, slots=True)
class MissingScopeSpec:
    """Serializable scope description passed between planners."""

    slot: str
    left_roots: tuple[DeviceRoot, ...]
    right_roots: tuple[DeviceRoot, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "left_roots", tuple(self.left_roots))
        object.__setattr__(self, "right_roots", tuple(self.right_roots))
        if not isinstance(self.slot, str) or not self.slot.strip():
            raise InvalidPlaylistSyncPlanError("a missing-entry scope requires a non-empty slot")
        if not self.left_roots or not self.right_roots:
            raise InvalidPlaylistSyncPlanError("a missing-entry scope requires both sides")
        for root in (*self.left_roots, *self.right_roots):
            if type(root) is not DeviceRoot:
                raise InvalidPlaylistSyncPlanError("a missing-entry scope contains a non-root value")
            if root.slot != self.slot:
                raise InvalidPlaylistSyncPlanError("every missing-entry root must belong to the scope slot")


@dataclass(frozen=True, slots=True)
class MissingScope:
    """Runtime scope with acquired transports for both mirrored sides."""

    slot: str
    left: tuple[MissingSide, ...]
    right: tuple[MissingSide, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "left", tuple(self.left))
        object.__setattr__(self, "right", tuple(self.right))
        if not isinstance(self.slot, str) or not self.slot.strip():
            raise InvalidPlaylistSyncPlanError("a missing-entry scope requires a non-empty slot")
        if not self.left or not self.right:
            raise InvalidPlaylistSyncPlanError("a missing-entry scope requires both sides")
        for side in (*self.left, *self.right):
            if type(side) is not MissingSide:
                raise InvalidPlaylistSyncPlanError("a missing-entry scope contains a non-side value")
            if side.root.slot != self.slot:
                raise InvalidPlaylistSyncPlanError("every missing-entry side must belong to the scope slot")
        seen: set[tuple[str, str]] = set()
        for side in (*self.left, *self.right):
            key = (side.entry.device_id.value, _root_key(side.entry, side.root))
            if key in seen:
                raise InvalidPlaylistSyncPlanError("missing-entry sides must be unique per device and root")
            seen.add(key)
        left_devices = {side.entry.device_id.value for side in self.left}
        right_devices = {side.entry.device_id.value for side in self.right}
        if left_devices & right_devices:
            raise InvalidPlaylistSyncPlanError("missing-entry sides must use disjoint devices")


@dataclass(frozen=True, slots=True)
class MissingEntryReport:
    """One reported line that is absent on every side of its scope."""

    line: int
    location: DeviceLocation

    def __post_init__(self) -> None:
        if type(self.line) is not int or self.line < 1:
            raise InvalidPlaylistSyncPlanError("a missing-entry report requires a positive line number")
        if type(self.location) is not DeviceLocation:
            raise InvalidPlaylistSyncPlanError("a missing-entry report requires a device location")


def _root_key(entry: DeviceEntry, root: DeviceRoot) -> str:
    return location_keys(DeviceLocation(device_id=entry.device_id, raw_path=root.raw)).path_key


def _relative_to_root(side: MissingSide, location: DeviceLocation) -> tuple[str, ...] | None:
    """Relative path components of a location inside a side root, or `None`."""
    device = side.entry.device
    if device is None or location.device_id != side.entry.device_id:
        return None
    try:
        root = device_path(device.kind, side.root.raw)
        path = device_path(device.kind, location.raw_path)
    except Exception:
        return None
    if path == root or not path.is_relative_to(root):
        return None
    return path.relative_to(root).parts


def _peer_location(side: MissingSide, relative: Sequence[str]) -> DeviceLocation | None:
    """Mirror one relative path into a peer root, refusing unsafe spellings."""
    device = side.entry.device
    if device is None:
        return None
    try:
        candidate = device_path(device.kind, side.root.raw).joinpath(*relative)
        raw = str(candidate)
        checked = device_path(device.kind, raw)
        if not checked.is_relative_to(device_path(device.kind, side.root.raw)):
            return None
    except Exception:
        return None
    try:
        return DeviceLocation(device_id=side.entry.device_id, raw_path=raw)
    except Exception:
        return None


class MissingEntriesPolicy:
    """Decide whether a both-absent line may be reported or removed."""

    def __init__(
        self,
        mode: MissingEntriesMode,
        scopes: Sequence[MissingScope],
        evidence: TransportEvidenceReader,
    ) -> None:
        if not isinstance(mode, MissingEntriesMode):
            raise InvalidPlaylistSyncPlanError("a missing-entry mode must be a MissingEntriesMode")
        self._mode = mode
        self._scopes = tuple(scopes)
        self._evidence = evidence
        self._cache: dict[tuple[str, str], MissingEntryDecision] = {}

    async def decide(self, location: DeviceLocation) -> MissingEntryDecision:
        """Return the sealed decision for one resolved playlist line."""
        if type(location) is not DeviceLocation:
            raise InvalidPlaylistSyncPlanError("a missing-entry decision requires a device location")
        if self._mode is MissingEntriesMode.OFF:
            return MissingEntryDecision.KEEP
        key = (location.device_id.value, location_keys(location).path_key)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        decision = await self._decide(location)
        if decision is not None:
            self._cache[key] = decision
            return decision
        return MissingEntryDecision.KEEP

    async def _decide(self, location: DeviceLocation) -> MissingEntryDecision | None:
        """Decide one location; `None` means ambiguous or unverified."""
        matches = self._matching_sides(location)
        if not matches:
            return None
        slots = {scope.slot for scope, _side in matches}
        if len(slots) != 1:
            return None
        source = matches[0][1]
        source_is_left = any(side is source for side in matches[0][0].left)
        source_key = (source.entry.device_id.value, _root_key(source.entry, source.root))
        peers: list[MissingSide] = []
        peers_seen: set[tuple[str, str]] = set()
        for scope, side in matches:
            side_is_left = any(item is side for item in scope.left)
            if side.entry.device_id != source.entry.device_id or side_is_left != source_is_left:
                return None
            if (side.entry.device_id.value, _root_key(side.entry, side.root)) != source_key:
                return None
            for peer in scope.right if side_is_left else scope.left:
                peer_key = (peer.entry.device_id.value, _root_key(peer.entry, peer.root))
                if peer_key in peers_seen:
                    continue
                peers_seen.add(peer_key)
                peers.append(peer)
        relative = _relative_to_root(source, location)
        if relative is None:
            return None
        candidates: list[tuple[MissingSide, DeviceLocation]] = []
        seen: set[tuple[str, str]] = set()
        for peer in peers:
            candidate = _peer_location(peer, relative)
            if candidate is None:
                return None
            peer_key = (candidate.device_id.value, location_keys(candidate).path_key)
            if peer_key in seen:
                continue
            seen.add(peer_key)
            candidates.append((peer, candidate))
        if not candidates:
            return None
        try:
            source_device = source.entry.device
            if source_device is None:
                return None
            source_fact = (await self._evidence.observe(source.transport, source_device, (location,)))[0]
            if source_fact is not None:
                return MissingEntryDecision.KEEP
            for peer, candidate in candidates:
                peer_device = peer.entry.device
                if peer_device is None:
                    return None
                fact = (await self._evidence.observe(peer.transport, peer_device, (candidate,)))[0]
                if fact is not None:
                    return MissingEntryDecision.KEEP
        except Exception:
            return None
        if self._mode is MissingEntriesMode.REPORT:
            return MissingEntryDecision.REPORT
        if self._mode is MissingEntriesMode.REMOVE:
            return MissingEntryDecision.REMOVE
        return MissingEntryDecision.KEEP

    def _matching_sides(self, location: DeviceLocation) -> list[tuple[MissingScope, MissingSide]]:
        matches: list[tuple[MissingScope, MissingSide]] = []
        for scope in self._scopes:
            scope_matches = [
                (scope, side) for side in (*scope.left, *scope.right) if _relative_to_root(side, location) is not None
            ]
            if len(scope_matches) > 1:
                return []
            matches.extend(scope_matches)
        return matches


__all__ = [
    "MissingEntriesPolicy",
    "MissingEntryDecision",
    "MissingEntryReport",
    "MissingScope",
    "MissingScopeSpec",
    "MissingSide",
]
