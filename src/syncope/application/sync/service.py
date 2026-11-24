"""Dry synchronization planning over immutable device snapshots."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import PurePosixPath
from uuid import uuid4

from syncope.application.devices.ports import DeviceRegistryProtocol, DeviceTransportProviderProtocol
from syncope.application.sync.ports import SyncSnapshotProviderProtocol
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, device_path
from syncope.domain.paths.models import CanonicalPath, DeviceLocation
from syncope.domain.paths.normalize import to_canonical, to_target
from syncope.domain.snapshots.models import DeviceSnapshot, TrackSnapshot
from syncope.domain.sync.models import (
    FileStructureMode,
    SyncAction,
    SyncActionKind,
    SyncConflict,
    SyncPlan,
    SyncTopology,
)


class SyncPlanningError(ValueError):
    """Raised when a dry plan cannot be built safely."""


def snapshot_fingerprint(snapshot: DeviceSnapshot) -> str:
    """Hash the complete observed facts and coverage of a snapshot."""
    payload = {
        "device_id": snapshot.device_id.value,
        "kind": snapshot.kind.value,
        "taken_at": snapshot.taken_at.astimezone(UTC).isoformat(),
        "scope": snapshot.scope,
        "scope_kind": snapshot.scope_kind.value,
        "excluded": snapshot.excluded,
        "complete": snapshot.complete,
        "entries": [
            {
                "path": entry.location.raw_path,
                "size": entry.size,
                "modified_at": entry.modified_at.astimezone(UTC).isoformat(),
            }
            for entry in sorted(snapshot.entries, key=lambda item: item.location.raw_path)
        ],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _same_fact(left: TrackSnapshot, right: TrackSnapshot) -> bool:
    return left.size == right.size and left.modified_at == right.modified_at


def _facts_by_canonical(
    snapshot: DeviceSnapshot,
    device: Device,
    *,
    scope_slot: str | None = None,
    audio_extensions: frozenset[str] | None = None,
) -> dict[CanonicalPath, TrackSnapshot]:
    grouped: dict[CanonicalPath, list[TrackSnapshot]] = defaultdict(list)
    for entry in snapshot.entries:
        canonical = to_canonical(entry.location, device)
        if canonical is None:
            raise SyncPlanningError(f"snapshot entry lies outside device roots: {entry.location.raw_path}")
        if scope_slot is not None and canonical.slot != scope_slot:
            continue
        if audio_extensions is not None:
            suffix = canonical.path.value.suffix.lower().lstrip(".")
            if suffix not in audio_extensions:
                continue
        grouped[canonical].append(entry)
    result: dict[CanonicalPath, TrackSnapshot] = {}
    for canonical, entries in grouped.items():
        first = min(entries, key=lambda item: item.location.raw_path)
        if any(not _same_fact(first, item) for item in entries[1:]):
            raise SyncPlanningError(f"mirrored roots disagree for {canonical.slot}/{canonical.path.value}")
        result[canonical] = first
    return result


def _target_location(canonical: CanonicalPath, device: Device, mode: FileStructureMode) -> DeviceLocation:
    if mode is FileStructureMode.PRESERVE_TREE:
        location = to_target(canonical, device)
        if location is None:
            if any(root.slot == canonical.slot for root in device.roots):
                raise SyncPlanningError(
                    f"device {device.device_id.value!r} has no target root for slot {canonical.slot!r}; "
                    f"its target root belongs to slot {device.target_root.slot!r}"
                )
            raise SyncPlanningError(f"device {device.device_id.value!r} has no root for slot {canonical.slot!r}")
        return location
    root = device.target_root
    if root.slot != canonical.slot:
        raise SyncPlanningError(
            f"device {device.device_id.value!r} cannot use flat layout for slot {canonical.slot!r}; "
            f"its target root belongs to slot {root.slot!r}"
        )
    name = PurePosixPath(*canonical.path.value.parts).name
    raw = str(device_path(device.kind, root.raw).joinpath(name))
    return DeviceLocation(device.device_id, raw)


class SyncPlanner:
    """Build deterministic, non-mutating plans for one device pair."""

    def __init__(
        self,
        *,
        topology: SyncTopology,
        structure_mode: FileStructureMode = FileStructureMode.PRESERVE_TREE,
        leader_device_id: DeviceId | None = None,
        conflict_policy: str = "ask",
        config_fingerprint: str = "",
        scope_pair_id: str | None = None,
        scope_slot: str | None = None,
        audio_extensions: tuple[str, ...] | None = None,
    ) -> None:
        self.topology = topology
        self.structure_mode = structure_mode
        self.leader_device_id = leader_device_id
        self.conflict_policy = conflict_policy
        self.config_fingerprint = config_fingerprint
        self.scope_pair_id = scope_pair_id
        self.scope_slot = scope_slot
        self.audio_extensions = (
            None
            if audio_extensions is None
            else frozenset(extension.strip().lower().lstrip(".") for extension in audio_extensions if extension.strip())
        )

    def plan(
        self,
        left: DeviceSnapshot,
        right: DeviceSnapshot,
        left_device: Device,
        right_device: Device,
        *,
        scope_slot: str | None = None,
    ) -> SyncPlan:
        if left.device_id != left_device.device_id or right.device_id != right_device.device_id:
            raise SyncPlanningError("snapshots and device descriptors must have matching identities")
        if left.kind is not left_device.kind or right.kind is not right_device.kind:
            raise SyncPlanningError("snapshot and device platform kinds must match")
        if left.device_id == right.device_id:
            raise SyncPlanningError("sync requires two different devices")
        effective_scope = self.scope_slot if scope_slot is None else scope_slot
        if effective_scope is not None and not effective_scope.strip():
            raise SyncPlanningError("plan scope slot must not be empty")
        if self.topology is SyncTopology.MASTER_PC:
            self._require_leader(DeviceKind.WINDOWS)
        elif self.topology is SyncTopology.MASTER_ANDROID:
            self._require_leader(DeviceKind.ANDROID)

        left_by_path = _facts_by_canonical(
            left,
            left_device,
            scope_slot=effective_scope,
            audio_extensions=self.audio_extensions,
        )
        right_by_path = _facts_by_canonical(
            right,
            right_device,
            scope_slot=effective_scope,
            audio_extensions=self.audio_extensions,
        )
        actions: list[SyncAction] = []
        conflicts: list[SyncConflict] = []
        for canonical in sorted(
            set(left_by_path) | set(right_by_path), key=lambda item: (item.slot, str(item.path.value))
        ):
            left_entry = left_by_path.get(canonical)
            right_entry = right_by_path.get(canonical)
            if left_entry is not None and right_entry is not None:
                if _same_fact(left_entry, right_entry):
                    actions.append(SyncAction(SyncActionKind.SKIP, canonical, right_entry.location))
                    continue
                source, _target, _source_device, target_device = self._resolve_changed(
                    canonical, left_entry, right_entry, left_device, right_device
                )
                if source is None:
                    conflicts.append(
                        self._conflict(canonical, left_entry, right_entry, left.device_id, right.device_id)
                    )
                else:
                    actions.append(
                        SyncAction(
                            SyncActionKind.COPY,
                            canonical,
                            _target_location(canonical, target_device, self.structure_mode),
                            source.location,
                            source.size,
                            source.modified_at,
                        )
                    )
                continue
            present = left_entry or right_entry
            assert present is not None
            present_device = left_device if left_entry is not None else right_device
            missing_snapshot = right if left_entry is not None else left
            missing_device = right_device if left_entry is not None else left_device
            source_is_leader = self._is_leader(present_device)
            if self.topology is SyncTopology.BIDIRECTIONAL:
                if present_device.kind is missing_device.kind or not missing_snapshot.complete:
                    conflicts.append(
                        self._conflict(
                            canonical,
                            left_entry,
                            right_entry,
                            left.device_id,
                            right.device_id,
                            reason="one_side_absent",
                        )
                    )
                else:
                    conflicts.append(
                        self._conflict(
                            canonical,
                            left_entry,
                            right_entry,
                            left.device_id,
                            right.device_id,
                            reason="one_side_absent",
                        )
                    )
            elif source_is_leader:
                actions.append(
                    SyncAction(
                        SyncActionKind.COPY,
                        canonical,
                        _target_location(canonical, missing_device, self.structure_mode),
                        present.location,
                        present.size,
                        present.modified_at,
                    )
                )
            elif missing_snapshot.complete:
                actions.append(
                    SyncAction(
                        SyncActionKind.DELETE,
                        canonical,
                        present.location,
                        expected_size=present.size,
                        expected_modified_at=present.modified_at,
                    )
                )
            else:
                actions.append(SyncAction(SyncActionKind.SKIP, canonical, present.location))

        return SyncPlan(
            topology=self.topology,
            actions=actions,
            conflicts=conflicts,
            plan_id=uuid4().hex,
            created_at=datetime.now(UTC),
            leader_device_id=self.leader_device_id,
            structure_mode=self.structure_mode,
            scope_pair_id=self.scope_pair_id,
            scope_slot=effective_scope,
            source_fingerprint=snapshot_fingerprint(left),
            target_fingerprint=snapshot_fingerprint(right),
            config_fingerprint=self.config_fingerprint,
        )

    def _require_leader(self, kind: DeviceKind) -> None:
        if self.leader_device_id is None:
            raise SyncPlanningError("master topology requires an explicit leader device")

    def _is_leader(self, device: Device) -> bool:
        return self.leader_device_id is not None and device.device_id == self.leader_device_id

    def _resolve_changed(
        self,
        canonical: CanonicalPath,
        left_entry: TrackSnapshot,
        right_entry: TrackSnapshot,
        left_device: Device,
        right_device: Device,
    ) -> tuple[TrackSnapshot | None, TrackSnapshot, Device, Device]:
        if self.topology is SyncTopology.MASTER_PC:
            return self._master_resolution(left_entry, right_entry, left_device, right_device, DeviceKind.WINDOWS)
        if self.topology is SyncTopology.MASTER_ANDROID:
            return self._master_resolution(left_entry, right_entry, left_device, right_device, DeviceKind.ANDROID)
        if self.conflict_policy == "ask":
            return None, right_entry, right_device, left_device
        if self.conflict_policy == "newest":
            if left_entry.modified_at == right_entry.modified_at:
                return None, right_entry, right_device, left_device
            return (
                (left_entry, right_entry, left_device, right_device)
                if left_entry.modified_at > right_entry.modified_at
                else (right_entry, left_entry, right_device, left_device)
            )
        selected = DeviceId(self.conflict_policy)
        if selected == left_device.device_id:
            return left_entry, right_entry, left_device, right_device
        if selected == right_device.device_id:
            return right_entry, left_entry, right_device, left_device
        return None, right_entry, right_device, left_device

    def _master_resolution(
        self,
        left_entry: TrackSnapshot,
        right_entry: TrackSnapshot,
        left_device: Device,
        right_device: Device,
        kind: DeviceKind,
    ) -> tuple[TrackSnapshot | None, TrackSnapshot, Device, Device]:
        if left_device.kind is kind:
            return left_entry, right_entry, left_device, right_device
        if right_device.kind is kind:
            return right_entry, left_entry, right_device, left_device
        raise SyncPlanningError(f"master topology requires a {kind.value} side")

    @staticmethod
    def _conflict(
        canonical: CanonicalPath,
        left: TrackSnapshot | None,
        right: TrackSnapshot | None,
        left_device_id: DeviceId,
        right_device_id: DeviceId,
        *,
        reason: str = "state_mismatch",
    ) -> SyncConflict:
        return SyncConflict(
            path=canonical,
            left=left_device_id,
            right=right_device_id,
            left_location=None if left is None else left.location,
            right_location=None if right is None else right.location,
            left_size=None if left is None else left.size,
            right_size=None if right is None else right.size,
            left_modified_at=None if left is None else left.modified_at,
            right_modified_at=None if right is None else right.modified_at,
            reason=reason,
        )


class TransportSnapshotProvider(SyncSnapshotProviderProtocol):
    """Acquire one transport for each requested snapshot and close it promptly."""

    def __init__(self, registry: DeviceRegistryProtocol, transports: DeviceTransportProviderProtocol) -> None:
        self._registry = registry
        self._transports = transports

    async def snapshot(self, device_id: DeviceId) -> tuple[Device, DeviceSnapshot]:
        entry = self._registry.get(device_id)
        if not entry.enabled or entry.device is None or entry.config_error is not None:
            raise SyncPlanningError(f"device {device_id.value!r} is not runnable")
        reason = self._transports.unavailable_reason(entry)
        if reason is not None:
            raise SyncPlanningError(f"device {device_id.value!r} is unavailable: {reason}")
        lease = await self._transports.acquire(entry)
        try:
            result = await lease.device.take_snapshot()
            return entry.device, result.snapshot
        finally:
            await lease.aclose()


class SyncService:
    """Application facade for a two-device dry plan."""

    def __init__(
        self,
        registry: DeviceRegistryProtocol,
        transports: DeviceTransportProviderProtocol,
        planner: SyncPlanner,
    ) -> None:
        self._registry = registry
        self._transports = transports
        self._planner = planner

    async def plan(
        self,
        left_device_id: DeviceId,
        right_device_id: DeviceId,
        *,
        slot: str | None = None,
    ) -> SyncPlan:
        if left_device_id == right_device_id:
            raise SyncPlanningError("sync requires two different devices")
        provider = TransportSnapshotProvider(self._registry, self._transports)
        left_device, left_snapshot = await provider.snapshot(left_device_id)
        right_device, right_snapshot = await provider.snapshot(right_device_id)
        return self._planner.plan(
            left_snapshot,
            right_snapshot,
            left_device,
            right_device,
            scope_slot=slot,
        )


def plan_to_dict(plan: SyncPlan) -> dict[str, object]:
    """Stable JSON projection for CLI and future plan persistence."""

    def location(value: DeviceLocation | None) -> dict[str, str] | None:
        return None if value is None else {"device_id": value.device_id.value, "path": value.raw_path}

    return {
        "version": 1,
        "plan_id": plan.plan_id,
        "created_at": None if plan.created_at is None else plan.created_at.astimezone(UTC).isoformat(),
        "topology": plan.topology.value,
        "leader_device_id": None if plan.leader_device_id is None else plan.leader_device_id.value,
        "structure_mode": plan.structure_mode.value,
        "scope_pair_id": plan.scope_pair_id,
        "scope_slot": plan.scope_slot,
        "source_fingerprint": plan.source_fingerprint,
        "target_fingerprint": plan.target_fingerprint,
        "config_fingerprint": plan.config_fingerprint,
        "algorithm_version": plan.algorithm_version,
        "actions": [
            {
                "kind": action.kind.value,
                "slot": action.path.slot,
                "path": str(action.path.path.value),
                "target": location(action.target),
                "source": location(action.source),
                "expected_size": action.expected_size,
                "expected_modified_at": (
                    None
                    if action.expected_modified_at is None
                    else action.expected_modified_at.astimezone(UTC).isoformat()
                ),
            }
            for action in plan.actions
        ],
        "conflicts": [
            {
                "slot": conflict.path.slot,
                "path": str(conflict.path.path.value),
                "left": conflict.left.value,
                "right": conflict.right.value,
                "left_location": location(conflict.left_location),
                "right_location": location(conflict.right_location),
                "reason": conflict.reason,
                "resolution": conflict.resolution,
            }
            for conflict in plan.conflicts
        ],
    }


__all__ = [
    "SyncPlanner",
    "SyncPlanningError",
    "SyncService",
    "TransportSnapshotProvider",
    "plan_to_dict",
    "snapshot_fingerprint",
]
