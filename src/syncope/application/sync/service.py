"""Dry synchronization planning over immutable device snapshots."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from uuid import uuid4

from syncope.application.devices.ports import (
    DeviceRegistryProtocol,
    DeviceTransportProviderProtocol,
    TransportLeaseProtocol,
)
from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.sync import SyncApplyOutcome, SyncPlanOutcome
from syncope.application.dto.tasks import SyncTaskContext, SyncTaskProgress, TaskError, TaskId
from syncope.application.errors import InvalidRequestError, SyncPlanNotFoundError
from syncope.application.sync.codec import compute_plan_fingerprint
from syncope.application.sync.evidence import (
    HashingBudget,
    SyncHashError,
    TransportEvidenceReader,
    full_sha256,
)
from syncope.application.sync.executor import SyncExecutor
from syncope.application.sync.ports import (
    FlatProofDeviceProtocol,
    LegacySyncSnapshotProviderProtocol,
    StoredSyncPlan,
    SyncEvidenceError,
    SyncRecoveryObservation,
    SyncStepRecord,
    SyncStepState,
)
from syncope.application.sync.scope import resolve_sync_scope
from syncope.application.tasks.ports import TaskUnitOfWorkFactory
from syncope.config.pairs import DirectoryPairsConfig
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot, device_path, path_key
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.paths.models import CanonicalPath, DeviceLocation, RelativePath
from syncope.domain.paths.normalize import location_in_root, to_canonical, to_target
from syncope.domain.snapshots.models import (
    DeviceSnapshot,
    SnapshotResult,
    SnapshotScopeKind,
    TrackSnapshot,
)
from syncope.domain.sync.models import (
    FileEvidence,
    FileStructureMode,
    FrozenSyncPlan,
    ResolvedSyncScope,
    SyncAction,
    SyncActionKind,
    SyncBlocker,
    SyncConflict,
    SyncCounts,
    SyncDeletePreview,
    SyncDeleteProof,
    SyncPlan,
    SyncSideIssue,
    SyncSlotScope,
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
            raise _InvalidCoverageError(device.device_id)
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


class TransportSnapshotProvider(LegacySyncSnapshotProviderProtocol):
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


class ScopeSnapshotProvider:
    """Observe exactly the frozen scope; completeness is never promoted."""

    async def snapshot(
        self,
        transport: BaseDevice,
        device: Device,
        scope: ResolvedSyncScope,
    ) -> SnapshotResult:
        if scope.mode == "slot":
            assert scope.slot is not None
            if not any(root.slot == scope.slot for root in device.roots):
                return SnapshotResult(
                    snapshot=DeviceSnapshot(
                        device_id=device.device_id,
                        taken_at=datetime.now(UTC),
                        entries=(),
                        kind=device.kind,
                        scope=(),
                        scope_kind=SnapshotScopeKind.LOCATIONS,
                        complete=True,
                    )
                )
            folder = CanonicalPath(scope.slot, RelativePath(PurePosixPath(".")))
            result = await transport.take_snapshot(folder)
        else:
            result = await transport.take_snapshot(None)
        if result.snapshot.device_id != device.device_id or result.snapshot.kind is not device.kind:
            raise SyncPlanningError("snapshot identity does not match the selected device")
        return result


class _InvalidCoverageError(Exception):
    """A snapshot entry lies outside the frozen scope roots."""

    def __init__(self, device_id: DeviceId) -> None:
        self.device_id = device_id
        super().__init__(f"snapshot entry lies outside device roots: {device_id.value}")


@dataclass(slots=True)
class _SideFacts:
    device: Device
    result: SnapshotResult
    facts: dict[CanonicalPath, FileEvidence]
    mirrors: dict[CanonicalPath, tuple[FileEvidence, ...]]
    complete: bool
    issues: tuple[SyncSideIssue, ...]
    transport: BaseDevice | None
    blocked: set[CanonicalPath] = field(default_factory=set)


def _seconds(value: datetime) -> int:
    return int(value.astimezone(UTC).timestamp())


def _metadata_equal(left: FileEvidence, right: FileEvidence) -> bool:
    return left.size == right.size and _seconds(left.modified_at) == _seconds(right.modified_at)


def _owner_root(device: Device, canonical: CanonicalPath) -> DeviceRoot | None:
    for root in device.roots:
        if root.slot != canonical.slot:
            continue
        try:
            location = location_in_root(canonical, device, root)
        except Exception:
            continue
        if to_canonical(location, device) == canonical:
            return root
    return None


def _scope_slot_roots(slot_scope: SyncSlotScope, left: bool) -> tuple[DeviceRoot, ...]:
    return slot_scope.left_roots if left else slot_scope.right_roots


def _scope_target(slot_scope: SyncSlotScope, left: bool) -> DeviceRoot | None:
    return slot_scope.left_target if left else slot_scope.right_target


def _in_selected_roots(device: Device, canonical: CanonicalPath, roots: tuple[DeviceRoot, ...]) -> bool:
    owner = _owner_root(device, canonical)
    return owner is not None and owner in roots


def _coverage_ok(
    result: SnapshotResult,
    device: Device,
    roots: tuple[DeviceRoot, ...],
    *,
    pair_mode: bool,
) -> bool:
    snapshot = result.snapshot
    if not snapshot.complete or result.issues or snapshot.scope_kind is not SnapshotScopeKind.LIBRARY:
        return False
    if not roots:
        return False
    scope_keys = {path_key(device.kind, raw) for raw in snapshot.scope}
    root_keys = {path_key(device.kind, root.raw) for root in roots}
    if not root_keys <= scope_keys:
        return False
    excluded_keys = {path_key(device.kind, raw) for raw in snapshot.excluded}
    device_excluded = {path_key(device.kind, root.raw) for root in device.excluded}
    return device_excluded <= excluded_keys


def _make_conflict(
    path: CanonicalPath,
    left_id: DeviceId,
    right_id: DeviceId,
    left_evidence: tuple[FileEvidence, ...],
    right_evidence: tuple[FileEvidence, ...],
    reason: str,
    *,
    resolution: str = "unresolved",
    preferred: DeviceId | None = None,
) -> SyncConflict:
    left = left_evidence[0] if left_evidence else None
    right = right_evidence[0] if right_evidence else None
    return SyncConflict(
        path=path,
        left=left_id,
        right=right_id,
        left_location=None if left is None else left.location,
        right_location=None if right is None else right.location,
        left_size=None if left is None else left.size,
        right_size=None if right is None else right.size,
        left_modified_at=None if left is None else left.modified_at,
        right_modified_at=None if right is None else right.modified_at,
        reason=reason,
        resolution=resolution,
        left_evidence=left_evidence,
        right_evidence=right_evidence,
        preferred_device_id=preferred,
    )


def _conflict_key(conflict: SyncConflict) -> tuple[str, str, str, str, str]:
    return (
        conflict.path.slot,
        str(conflict.path.path.value),
        conflict.reason,
        conflict.left.value,
        conflict.right.value,
    )


def _coverage_structure_ok(
    result: SnapshotResult,
    device: Device,
    expected_roots: tuple[DeviceRoot, ...],
    *,
    pair_mode: bool,
) -> bool:
    """Whether a snapshot describes exactly the requested root coverage.

    `all` and `slot` require the exact selected root set; `pair` accepts the
    full-library scope as long as both pair roots are present. Applicable
    exclusions must be declared; extra exclusions only reduce coverage.
    """
    snapshot = result.snapshot
    if snapshot.scope_kind is not SnapshotScopeKind.LIBRARY:
        return False
    if not expected_roots:
        return True
    scope_keys = {path_key(device.kind, raw) for raw in snapshot.scope}
    expected_keys = {path_key(device.kind, root.raw) for root in expected_roots}
    if pair_mode:
        if not expected_keys <= scope_keys:
            return False
    elif scope_keys != expected_keys:
        return False
    excluded_keys = {path_key(device.kind, raw) for raw in snapshot.excluded}
    device_excluded = {path_key(device.kind, root.raw) for root in device.excluded}
    return device_excluded <= excluded_keys


def _side_issues(result: SnapshotResult, device: Device) -> tuple[SyncSideIssue, ...]:
    return tuple(
        SyncSideIssue(device_id=device.device_id, code=issue.kind.value, path=issue.path) for issue in result.issues
    )


async def _prepare_side(
    result: SnapshotResult,
    device: Device,
    slot_scope: SyncSlotScope,
    *,
    left: bool,
    pair_mode: bool,
    audio_extensions: frozenset[str] | None,
    transport: BaseDevice | None,
    budget: HashingBudget,
    conflicts: dict[tuple[str, str, str, str, str], SyncConflict],
    left_id: DeviceId,
    right_id: DeviceId,
    proof: SnapshotResult | None = None,
) -> _SideFacts:
    roots = _scope_slot_roots(slot_scope, left)
    grouped: dict[CanonicalPath, list[FileEvidence]] = defaultdict(list)
    entries_by_key: dict[str, TrackSnapshot] = {}
    proof_mismatch: set[CanonicalPath] = set()
    main_keys: set[str] = set()
    proof_authoritative = proof is not None and proof.snapshot.complete and not proof.issues
    if proof_authoritative:
        assert proof is not None
        for entry in proof.snapshot.entries:
            entries_by_key[path_key(device.kind, entry.location.raw_path)] = entry
    else:
        for entry in result.snapshot.entries:
            key = path_key(device.kind, entry.location.raw_path)
            main_keys.add(key)
            entries_by_key[key] = entry
        if proof is not None:
            proof_keys = {path_key(device.kind, entry.location.raw_path) for entry in proof.snapshot.entries}
            for key in main_keys - proof_keys:
                entry = entries_by_key[key]
                canonical = to_canonical(entry.location, device)
                if canonical is not None:
                    proof_mismatch.add(canonical)
            for entry in proof.snapshot.entries:
                key = path_key(device.kind, entry.location.raw_path)
                existing = entries_by_key.get(key)
                if existing is None:
                    entries_by_key[key] = entry
                    continue
                if (existing.size, _seconds(existing.modified_at)) != (entry.size, _seconds(entry.modified_at)):
                    canonical = to_canonical(entry.location, device)
                    if canonical is not None:
                        proof_mismatch.add(canonical)
    for entry in entries_by_key.values():
        canonical = to_canonical(entry.location, device)
        if canonical is None:
            raise _InvalidCoverageError(device.device_id)
        if canonical.slot != slot_scope.slot:
            continue
        if pair_mode and not _in_selected_roots(device, canonical, roots):
            continue
        if audio_extensions is not None:
            suffix = canonical.path.value.suffix.lower().lstrip(".")
            if suffix not in audio_extensions:
                continue
        if canonical in proof_mismatch:
            conflict = _make_conflict(
                canonical,
                left_id,
                right_id,
                (FileEvidence(entry.location, entry.size, entry.modified_at),) if left else (),
                () if left else (FileEvidence(entry.location, entry.size, entry.modified_at),),
                "target_unverified",
            )
            conflicts[_conflict_key(conflict)] = conflict
            continue
        grouped[canonical].append(FileEvidence(location=entry.location, size=entry.size, modified_at=entry.modified_at))
    facts: dict[CanonicalPath, FileEvidence] = {}
    mirrors: dict[CanonicalPath, tuple[FileEvidence, ...]] = {}
    blocked: set[CanonicalPath] = set()
    for canonical in sorted(grouped, key=lambda item: (item.slot, str(item.path.value))):
        instances = tuple(
            sorted(
                grouped[canonical],
                key=lambda item: (path_key(device.kind, item.location.raw_path), item.location.raw_path),
            )
        )
        mirrors[canonical] = instances
        if len(instances) == 1:
            facts[canonical] = instances[0]
            continue
        digests: list[str] = []
        failed = False
        for evidence in instances:
            if transport is None:
                failed = True
                break
            try:
                digests.append(
                    await full_sha256(
                        transport,
                        device,
                        evidence.location,
                        size=evidence.size,
                        modified_at=evidence.modified_at,
                        budget=budget,
                    )
                )
            except SyncHashError:
                failed = True
                break
        if failed or len(set(digests)) != 1:
            blocked.add(canonical)
            conflict = _make_conflict(
                canonical,
                left_id,
                right_id,
                instances if left else (),
                () if left else instances,
                "mirror_mismatch",
            )
            conflicts[_conflict_key(conflict)] = conflict
            continue
        representative = instances[0]
        facts[canonical] = FileEvidence(
            location=representative.location,
            size=representative.size,
            modified_at=representative.modified_at,
            sha256=digests[0],
        )
    if device.kind is DeviceKind.WINDOWS:
        folded: dict[tuple[str, tuple[str, ...]], list[CanonicalPath]] = defaultdict(list)
        for canonical in facts:
            folded[(canonical.slot, tuple(part.lower() for part in canonical.path.value.parts))].append(canonical)
        for paths in folded.values():
            if len(paths) < 2:
                continue
            ordered = sorted(paths, key=lambda item: str(item.path.value))
            for canonical in ordered:
                blocked.add(canonical)
                conflict = _make_conflict(
                    canonical,
                    left_id,
                    right_id,
                    (facts[canonical],) if left else (),
                    () if left else (facts[canonical],),
                    "case_collision",
                )
                conflicts[_conflict_key(conflict)] = conflict
    return _SideFacts(
        device=device,
        result=result,
        facts=facts,
        mirrors=mirrors,
        complete=proof_authoritative
        or (proof is None and result.snapshot.complete and not result.issues)
        or (
            proof is not None
            and not proof_authoritative
            and not proof_mismatch
            and result.snapshot.complete
            and not result.issues
            and proof.snapshot.complete
            and not proof.issues
        ),
        issues=()
        if proof_authoritative
        else _side_issues(result, device) + (() if proof is None else _side_issues(proof, device)),
        transport=transport,
        blocked=blocked,
    )


def _preferred_side(
    topology: SyncTopology,
    conflict_policy: str,
    leader_id: DeviceId | None,
    left_id: DeviceId,
    right_id: DeviceId,
    left_evidence: FileEvidence | None,
    right_evidence: FileEvidence | None,
) -> DeviceId | None:
    if topology is not SyncTopology.BIDIRECTIONAL:
        return leader_id
    if conflict_policy == "ask":
        return None
    if conflict_policy == "newest":
        if left_evidence is None or right_evidence is None:
            return None
        left_seconds = _seconds(left_evidence.modified_at)
        right_seconds = _seconds(right_evidence.modified_at)
        if left_seconds == right_seconds:
            return None
        return left_id if left_seconds > right_seconds else right_id
    if conflict_policy == left_id.value:
        return left_id
    if conflict_policy == right_id.value:
        return right_id
    return None


@dataclass(slots=True)
class _MutableCounts:
    metadata_match: int = 0
    content_match: int = 0


async def _resolve_same_path(
    canonical: CanonicalPath,
    left_side: _SideFacts,
    right_side: _SideFacts,
    *,
    right_canonical: CanonicalPath | None = None,
    conflict_path: CanonicalPath | None = None,
    topology: SyncTopology,
    conflict_policy: str,
    leader_id: DeviceId | None,
    budget: HashingBudget,
    counts: _MutableCounts,
    conflicts: dict[tuple[str, str, str, str, str], SyncConflict],
    blockers: dict[tuple[str, str | None], SyncBlocker],
) -> None:
    left_evidence = left_side.facts[canonical]
    right_evidence = right_side.facts[right_canonical or canonical]
    if _metadata_equal(left_evidence, right_evidence):
        counts.metadata_match += 1
        return
    digests: list[str] = []
    failed = False
    for side, evidence in ((left_side, left_evidence), (right_side, right_evidence)):
        if side.transport is None:
            failed = True
            break
        try:
            digests.append(
                await full_sha256(
                    side.transport,
                    side.device,
                    evidence.location,
                    size=evidence.size,
                    modified_at=evidence.modified_at,
                    budget=budget,
                )
            )
        except SyncHashError:
            failed = True
            break
    preferred = _preferred_side(
        topology,
        conflict_policy,
        leader_id,
        left_side.device.device_id,
        right_side.device.device_id,
        left_evidence,
        right_evidence,
    )
    resolution = "preferred_blocked" if preferred is not None else "unresolved"
    if not failed and len(set(digests)) == 1:
        counts.content_match += 1
        return
    reason = "content_unverified" if failed else "occupied_target"
    conflict = _make_conflict(
        conflict_path or canonical,
        left_side.device.device_id,
        right_side.device.device_id,
        (left_evidence,),
        (right_evidence,),
        reason,
        resolution=resolution,
        preferred=preferred,
    )
    conflicts[_conflict_key(conflict)] = conflict


async def _prove_absent(
    leader_side: _SideFacts,
    canonical: CanonicalPath,
    roots: tuple[DeviceRoot, ...],
    reader: TransportEvidenceReader,
) -> tuple[bool, FileEvidence | None]:
    """Targeted absence in every selected leader root; positive is a conflict."""
    if leader_side.transport is None:
        return False, None
    for root in roots:
        try:
            location = location_in_root(canonical, leader_side.device, root)
        except Exception:
            return False, None
        try:
            observed = await reader.observe(leader_side.transport, leader_side.device, (location,))
        except SyncEvidenceError:
            return False, None
        if observed[0] is not None:
            return False, observed[0]
    return True, None


async def _exact_target_absent(
    reader: TransportEvidenceReader,
    target_side: _SideFacts,
    location: DeviceLocation,
) -> tuple[bool, str | None]:
    if target_side.transport is None:
        return False, "target_unverified"
    try:
        observed = await reader.observe(target_side.transport, target_side.device, (location,))
    except SyncEvidenceError:
        return False, "target_unverified"
    if observed[0] is None:
        return True, None
    return False, "target_collision"


def _target_root_for(slot_scope: SyncSlotScope, side: _SideFacts, left_id: DeviceId) -> DeviceRoot | None:
    return slot_scope.left_target if side.device.device_id == left_id else slot_scope.right_target


def _casefold_key(canonical: CanonicalPath) -> tuple[str, tuple[str, ...]]:
    return canonical.slot, tuple(part.lower() for part in canonical.path.value.parts)


def _path_related(left: CanonicalPath, right: CanonicalPath) -> bool:
    if left.slot != right.slot:
        return False
    left_text = str(left.path.value)
    right_text = str(right.path.value)
    return (
        left_text == right_text
        or left_text.startswith(right_text.rstrip("/") + "/")
        or right_text.startswith(left_text.rstrip("/") + "/")
    )


def _raw_related(device: Device, left: str, right: str) -> bool:
    left_key = path_key(device.kind, left)
    right_key = path_key(device.kind, right)
    separator = "\\" if device.kind is DeviceKind.WINDOWS else "/"
    left_text = left_key.rstrip(separator)
    right_text = right_key.rstrip(separator)
    return (
        left_text == right_text
        or left_text.startswith(right_text + separator)
        or right_text.startswith(left_text + separator)
    )


def _config_fingerprint(
    scope: ResolvedSyncScope,
    left: Device,
    right: Device,
    topology: SyncTopology,
    structure_mode: FileStructureMode,
    leader_id: DeviceId | None,
    conflict_policy: str,
    audio_extensions: frozenset[str] | None,
    config_context: Mapping[str, object] | None = None,
) -> str:
    payload = {
        "algorithm_version": 2,
        "topology": topology.value,
        "structure_mode": structure_mode.value,
        "leader": None if leader_id is None else leader_id.value,
        "conflict_policy": conflict_policy,
        "audio_extensions": sorted(audio_extensions or ()),
        "hash_budget": {
            "max_file_bytes": HashingBudget().max_file_bytes,
            "max_plan_bytes": HashingBudget().max_plan_bytes,
            "max_seconds": HashingBudget().max_seconds,
        },
        "entries": dict(config_context or {}),
        "scope": {
            "mode": scope.mode,
            "pair_id": scope.pair_id,
            "slot": scope.slot,
            "slots": [
                {
                    "slot": item.slot,
                    "left_roots": sorted((root.slot, path_key(left.kind, root.raw)) for root in item.left_roots),
                    "right_roots": sorted((root.slot, path_key(right.kind, root.raw)) for root in item.right_roots),
                    "left_target": None if item.left_target is None else path_key(left.kind, item.left_target.raw),
                    "right_target": None if item.right_target is None else path_key(right.kind, item.right_target.raw),
                }
                for item in scope.slots
            ],
        },
        "left": {
            "id": left.device_id.value,
            "kind": left.kind.value,
            "roots": sorted((root.slot, path_key(left.kind, root.raw)) for root in left.roots),
            "excluded": sorted((root.slot, path_key(left.kind, root.raw)) for root in left.excluded),
            "target": path_key(left.kind, left.target_root.raw),
        },
        "right": {
            "id": right.device_id.value,
            "kind": right.kind.value,
            "roots": sorted((root.slot, path_key(right.kind, root.raw)) for root in right.roots),
            "excluded": sorted((root.slot, path_key(right.kind, root.raw)) for root in right.excluded),
            "target": path_key(right.kind, right.target_root.raw),
        },
    }
    return _digest(payload)


def _side_fingerprint(
    sides: Mapping[str, _SideFacts],
    scope: ResolvedSyncScope,
    *,
    left: bool,
    device: Device,
) -> str:
    slots: list[dict[str, object]] = []
    for slot_scope in scope.pair_slots:
        side = sides.get(slot_scope.slot)
        if side is None:
            slots.append(
                {
                    "slot": slot_scope.slot,
                    "selected_roots": sorted(
                        path_key(device.kind, root.raw) for root in _scope_slot_roots(slot_scope, left)
                    ),
                    "complete": False,
                    "scope": [],
                    "excluded": [],
                    "facts": [],
                    "issues": [("invalid_coverage", "")],
                }
            )
            continue
        slots.append(
            {
                "slot": slot_scope.slot,
                "selected_roots": sorted(
                    path_key(device.kind, root.raw) for root in _scope_slot_roots(slot_scope, left)
                ),
                "complete": side.complete,
                "scope": sorted(path_key(device.kind, raw) for raw in side.result.snapshot.scope),
                "excluded": sorted(path_key(device.kind, raw) for raw in side.result.snapshot.excluded),
                "facts": [
                    {
                        "slot": canonical.slot,
                        "path": str(canonical.path.value),
                        "size": evidence.size,
                        "mtime": _seconds(evidence.modified_at),
                        "sha256": evidence.sha256,
                        "locations": sorted(
                            path_key(device.kind, item.location.raw_path) for item in side.mirrors[canonical]
                        ),
                    }
                    for canonical, evidence in sorted(
                        side.facts.items(),
                        key=lambda item: (item[0].slot, str(item[0].path.value)),
                    )
                ],
                "issues": sorted((issue.code, issue.path or "") for issue in side.issues),
            }
        )
    return _digest(
        {
            "device_id": device.device_id.value,
            "kind": device.kind.value,
            "slots": slots,
        }
    )


def _digest(payload: object) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()


def _action_sort_key(action: SyncAction, left: Device, right: Device) -> tuple[object, ...]:
    source = action.source
    assert source is not None
    source_kind = left.kind if source.device_id == left.device_id else right.kind
    target_kind = left.kind if action.target.device_id == left.device_id else right.kind
    return (
        action.path.slot,
        str(action.path.path.value),
        source.device_id.value,
        path_key(source_kind, source.raw_path),
        action.target.device_id.value,
        path_key(target_kind, action.target.raw_path),
    )


def _action_fingerprint_payload(action: SyncAction, left: Device, right: Device) -> dict[str, object]:
    source = action.source
    assert source is not None
    source_kind = left.kind if source.device_id == left.device_id else right.kind
    target_kind = left.kind if action.target.device_id == left.device_id else right.kind
    return {
        "kind": action.kind.value,
        "slot": action.path.slot,
        "path": str(action.path.path.value),
        "source": [source.device_id.value, path_key(source_kind, source.raw_path)],
        "target": [action.target.device_id.value, path_key(target_kind, action.target.raw_path)],
        "size": action.expected_size,
        "mtime": None if action.expected_modified_at is None else _seconds(action.expected_modified_at),
        "sha256": action.expected_sha256,
    }


def _plan_fingerprint(
    topology: SyncTopology,
    structure_mode: FileStructureMode,
    leader_id: DeviceId | None,
    left: Device,
    right: Device,
    scope: ResolvedSyncScope,
    actions: tuple[SyncAction, ...],
    conflicts: tuple[SyncConflict, ...],
    previews: tuple[SyncDeletePreview, ...],
    counts: SyncCounts,
    config_fingerprint: str,
    left_fingerprint: str,
    right_fingerprint: str,
    observations_complete: bool,
    issues: tuple[SyncSideIssue, ...],
    blockers: tuple[SyncBlocker, ...],
) -> str:
    payload = {
        "algorithm_version": 2,
        "topology": topology.value,
        "structure_mode": structure_mode.value,
        "leader": None if leader_id is None else leader_id.value,
        "left": left.device_id.value,
        "right": right.device_id.value,
        "scope": {
            "mode": scope.mode,
            "pair_id": scope.pair_id,
            "slot": scope.slot,
            "slots": [
                {
                    "slot": item.slot,
                    "left_roots": sorted(path_key(left.kind, root.raw) for root in item.left_roots),
                    "right_roots": sorted(path_key(right.kind, root.raw) for root in item.right_roots),
                    "left_target": None if item.left_target is None else path_key(left.kind, item.left_target.raw),
                    "right_target": None if item.right_target is None else path_key(right.kind, item.right_target.raw),
                }
                for item in scope.pair_slots
            ],
        },
        "config": config_fingerprint,
        "left_fingerprint": left_fingerprint,
        "right_fingerprint": right_fingerprint,
        "observations_complete": observations_complete,
        "issues": sorted((issue.device_id.value, issue.code, issue.path or "") for issue in issues),
        "blockers": sorted((blocker.code, blocker.slot or "") for blocker in blockers),
        "counts": {"metadata_match": counts.metadata_match, "content_match": counts.content_match},
        "actions": [
            _action_fingerprint_payload(action, left, right)
            for action in sorted(actions, key=lambda item: (item.path.slot, str(item.path.path.value)))
        ],
        "conflicts": [
            {
                "slot": conflict.path.slot,
                "path": str(conflict.path.path.value),
                "reason": conflict.reason,
                "resolution": conflict.resolution,
                "left": sorted(path_key(left.kind, item.location.raw_path) for item in conflict.left_evidence),
                "right": sorted(path_key(right.kind, item.location.raw_path) for item in conflict.right_evidence),
            }
            for conflict in sorted(conflicts, key=lambda item: (item.path.slot, str(item.path.path.value), item.reason))
        ],
        "previews": [
            {
                "slot": preview.path.slot,
                "path": str(preview.path.path.value),
                "target": [
                    preview.target.location.device_id.value,
                    path_key(
                        right.kind if preview.target.location.device_id == right.device_id else left.kind,
                        preview.target.location.raw_path,
                    ),
                ],
                "proof": preview.proof,
            }
            for preview in sorted(previews, key=lambda item: (item.path.slot, str(item.path.path.value)))
        ],
    }
    return _digest(payload)


def _filter_actions(
    candidates: list[SyncAction],
    conflicts: dict[tuple[str, str, str, str, str], SyncConflict],
    previews: list[SyncDeletePreview],
    left: Device,
    right: Device,
    scope: ResolvedSyncScope,
    structure_mode: FileStructureMode,
) -> tuple[list[SyncAction], list[SyncConflict]]:
    """Remove every candidate that could touch a conflicted component.

    Canonical paths are compared case-insensitively when Windows participates;
    physical evidence, preview targets and projected flat/preserve destination
    paths reserve their raw locations. Target/source collisions block the whole
    transitive connected component.
    """

    def device_for(device_id: DeviceId) -> Device:
        return left if device_id == left.device_id else right

    windows = left.kind is DeviceKind.WINDOWS or right.kind is DeviceKind.WINDOWS
    slot_scopes = {item.slot: item for item in scope.slots}

    def canonical_related(first: CanonicalPath, second: CanonicalPath) -> bool:
        if first.slot != second.slot:
            return False
        first_text = str(first.path.value)
        second_text = str(second.path.value)
        if windows:
            first_text = first_text.lower()
            second_text = second_text.lower()
        return (
            first_text == second_text
            or first_text.startswith(second_text.rstrip("/") + "/")
            or second_text.startswith(first_text.rstrip("/") + "/")
        )

    blocked_canonicals = [conflict.path for conflict in conflicts.values() if conflict.path.path.value.parts]
    blocked_canonicals.extend(preview.path for preview in previews)
    blocked_locations: list[tuple[DeviceId, str]] = []
    for conflict in conflicts.values():
        for evidence in (*conflict.left_evidence, *conflict.right_evidence):
            blocked_locations.append((evidence.location.device_id, evidence.location.raw_path))
    for preview in previews:
        blocked_locations.append((preview.target.location.device_id, preview.target.location.raw_path))

    def add_projected(path: CanonicalPath) -> None:
        slot_scope = slot_scopes.get(path.slot)
        if slot_scope is None:
            return
        target_path = path
        if structure_mode is FileStructureMode.FLAT:
            target_path = CanonicalPath(path.slot, RelativePath(PurePosixPath(path.path.value.name)))
        for side, target_root in (
            (left, slot_scope.left_target),
            (right, slot_scope.right_target),
        ):
            if target_root is None:
                continue
            try:
                location = location_in_root(target_path, side, target_root)
            except Exception:
                continue
            blocked_locations.append((side.device_id, location.raw_path))

    for blocked in blocked_canonicals:
        add_projected(blocked)

    def action_blocked(action: SyncAction) -> bool:
        if any(canonical_related(action.path, blocked) for blocked in blocked_canonicals):
            return True
        source = action.source
        for device_id, raw in blocked_locations:
            device = device_for(device_id)
            if action.target.device_id == device_id and _raw_related(device, action.target.raw_path, raw):
                return True
            if source is not None and source.device_id == device_id and _raw_related(device, source.raw_path, raw):
                return True
        return False

    kept = [action for action in candidates if not action_blocked(action)]

    def collides(first: SyncAction, second: SyncAction) -> bool:
        first_target = device_for(first.target.device_id)
        if first.target.device_id == second.target.device_id and _raw_related(
            first_target, first.target.raw_path, second.target.raw_path
        ):
            return True
        second_source = second.source
        assert second_source is not None
        if first.target.device_id == second_source.device_id and _raw_related(
            first_target, first.target.raw_path, second_source.raw_path
        ):
            return True
        second_target = device_for(second.target.device_id)
        first_source = first.source
        assert first_source is not None
        return first_source.device_id == second.target.device_id and _raw_related(
            second_target, first_source.raw_path, second.target.raw_path
        )

    extra: list[SyncConflict] = []
    removed: set[int] = set()
    for index in range(len(kept)):
        if index in removed:
            continue
        component = {index}
        stack = [index]
        while stack:
            current = stack.pop()
            for other_index, other in enumerate(kept):
                if other_index in component or other_index in removed:
                    continue
                if collides(kept[current], other):
                    component.add(other_index)
                    stack.append(other_index)
        if len(component) > 1:
            removed.update(component)
            for component_index in component:
                extra.append(
                    _make_conflict(
                        kept[component_index].path,
                        left.device_id,
                        right.device_id,
                        (),
                        (),
                        "target_collision",
                    )
                )
    kept = [action for index, action in enumerate(kept) if index not in removed]
    return kept, extra


async def _plan_slot(
    slot_scope: SyncSlotScope,
    left_side: _SideFacts,
    right_side: _SideFacts,
    *,
    left_id: DeviceId,
    right_id: DeviceId,
    topology: SyncTopology,
    leader_id: DeviceId | None,
    structure_mode: FileStructureMode,
    conflict_policy: str,
    reader: TransportEvidenceReader,
    budget: HashingBudget,
    flat_proofs: Mapping[DeviceId, SnapshotResult],
    pair_mode: bool,
) -> tuple[
    list[SyncAction],
    dict[tuple[str, str, str, str, str], SyncConflict],
    list[SyncDeletePreview],
    _MutableCounts,
    dict[tuple[str, str | None], SyncBlocker],
    list[SyncSideIssue],
]:
    conflicts: dict[tuple[str, str, str, str, str], SyncConflict] = {}
    blockers: dict[tuple[str, str | None], SyncBlocker] = {}
    issues: list[SyncSideIssue] = []
    counts = _MutableCounts()
    previews: list[SyncDeletePreview] = []
    if not slot_scope.left_roots or not slot_scope.right_roots:
        empty = CanonicalPath(slot_scope.slot, RelativePath(PurePosixPath(".")))
        conflict = _make_conflict(empty, left_id, right_id, (), (), "missing_peer_scope")
        conflicts[_conflict_key(conflict)] = conflict
        return [], conflicts, previews, counts, blockers, issues

    async def make_copy(source_side: _SideFacts, target_side: _SideFacts, canonical: CanonicalPath) -> None:
        source = source_side.facts[canonical]
        target_root = _target_root_for(slot_scope, target_side, left_id)
        if target_root is None:
            conflict = _make_conflict(
                canonical,
                left_id,
                right_id,
                (source,) if source_side is left_side else (),
                () if source_side is left_side else (source,),
                "missing_target_root",
            )
            conflicts[_conflict_key(conflict)] = conflict
            return
        if structure_mode is FileStructureMode.PRESERVE_TREE:
            target_canonical = canonical
        else:
            name = canonical.path.value.name
            target_canonical = CanonicalPath(canonical.slot, RelativePath(PurePosixPath(name)))
        if structure_mode is FileStructureMode.PRESERVE_TREE:
            for root in _scope_slot_roots(slot_scope, target_side is left_side):
                try:
                    candidate_location = location_in_root(canonical, target_side.device, root)
                except Exception:
                    conflict = _make_conflict(
                        canonical,
                        left_id,
                        right_id,
                        (source,) if source_side is left_side else (),
                        () if source_side is left_side else (source,),
                        "invalid_target",
                    )
                    conflicts[_conflict_key(conflict)] = conflict
                    return
                absent, reason = await _exact_target_absent(reader, target_side, candidate_location)
                if not absent:
                    assert reason is not None
                    conflict = _make_conflict(
                        canonical,
                        left_id,
                        right_id,
                        (source,) if source_side is left_side else (),
                        () if source_side is left_side else (source,),
                        reason,
                    )
                    conflicts[_conflict_key(conflict)] = conflict
                    return
        try:
            target_location = location_in_root(target_canonical, target_side.device, target_root)
        except Exception:
            conflict = _make_conflict(
                canonical,
                left_id,
                right_id,
                (source,) if source_side is left_side else (),
                () if source_side is left_side else (source,),
                "invalid_target",
            )
            conflicts[_conflict_key(conflict)] = conflict
            return
        if structure_mode is FileStructureMode.FLAT:
            absent, reason = await _exact_target_absent(reader, target_side, target_location)
            if not absent:
                assert reason is not None
                conflict = _make_conflict(
                    canonical,
                    left_id,
                    right_id,
                    (source,) if source_side is left_side else (),
                    () if source_side is left_side else (source,),
                    reason,
                )
                conflicts[_conflict_key(conflict)] = conflict
                return
        actions.append(
            SyncAction(
                kind=SyncActionKind.COPY,
                path=canonical,
                source=source.location,
                target=target_location,
                expected_size=source.size,
                expected_modified_at=source.modified_at,
                expected_sha256=source.sha256,
            )
        )

    async def make_preview(leader_side: _SideFacts, follower_side: _SideFacts, canonical: CanonicalPath) -> None:
        proof: SyncDeleteProof | None = None
        if structure_mode is FileStructureMode.PRESERVE_TREE:
            absent, positive = await _prove_absent(
                leader_side,
                canonical,
                _scope_slot_roots(slot_scope, leader_side is left_side),
                reader,
            )
            if positive is not None:
                conflict = _make_conflict(
                    canonical,
                    left_id,
                    right_id,
                    (positive,) if leader_side is left_side else (),
                    () if leader_side is left_side else (positive,),
                    "target_collision",
                )
                conflicts[_conflict_key(conflict)] = conflict
                return
            if absent:
                proof = "exact_locations"
        elif leader_side.device.kind is DeviceKind.WINDOWS:
            if _coverage_ok(
                leader_side.result,
                leader_side.device,
                _scope_slot_roots(slot_scope, leader_side is left_side),
                pair_mode=pair_mode,
            ):
                proof = "recursive_names"
        else:
            flat = flat_proofs.get(leader_side.device.device_id)
            if flat is not None and flat.snapshot.complete and not flat.issues:
                proof = "recursive_names"
            else:
                issues.append(
                    SyncSideIssue(
                        device_id=leader_side.device.device_id,
                        code="flat_proof_unavailable",
                        path=None,
                    )
                )
        if proof is None:
            conflict = _make_conflict(
                canonical,
                left_id,
                right_id,
                (follower_side.facts[canonical],) if follower_side is left_side else (),
                () if follower_side is left_side else (follower_side.facts[canonical],),
                "absence_unproven",
            )
            conflicts[_conflict_key(conflict)] = conflict
            return
        for evidence in follower_side.mirrors[canonical]:
            previews.append(
                SyncDeletePreview(
                    path=canonical,
                    target=evidence,
                    leader_device_id=leader_side.device.device_id,
                    proof=proof,
                )
            )

    actions: list[SyncAction] = []
    deferred: list[tuple[_SideFacts, _SideFacts, CanonicalPath]] = []

    async def process_one_sided(source_side: _SideFacts, target_side: _SideFacts, canonical: CanonicalPath) -> None:
        if topology is SyncTopology.BIDIRECTIONAL or source_side.device.device_id == leader_id:
            deferred.append((source_side, target_side, canonical))
        else:
            await make_preview(target_side, source_side, canonical)

    if structure_mode is FileStructureMode.PRESERVE_TREE:
        left_keys = set(left_side.facts)
        right_keys = set(right_side.facts)
        for canonical in sorted(left_keys & right_keys, key=lambda item: (item.slot, str(item.path.value))):
            await _resolve_same_path(
                canonical,
                left_side,
                right_side,
                topology=topology,
                conflict_policy=conflict_policy,
                leader_id=leader_id,
                budget=budget,
                counts=counts,
                conflicts=conflicts,
                blockers=blockers,
            )
        left_only = sorted(left_keys - right_keys, key=lambda item: (item.slot, str(item.path.value)))
        right_only = sorted(right_keys - left_keys, key=lambda item: (item.slot, str(item.path.value)))
        if left_side.device.kind is DeviceKind.WINDOWS or right_side.device.kind is DeviceKind.WINDOWS:
            right_folded = {_casefold_key(item): item for item in right_only}
            for canonical in left_only:
                alias = right_folded.get(_casefold_key(canonical))
                if alias is None:
                    continue
                conflict = _make_conflict(
                    canonical,
                    left_id,
                    right_id,
                    (left_side.facts[canonical],),
                    (right_side.facts[alias],),
                    "case_collision",
                )
                conflicts[_conflict_key(conflict)] = conflict
                left_side.blocked.add(canonical)
                right_side.blocked.add(alias)
            left_folded = {_casefold_key(item): item for item in left_only}
            for canonical in right_only:
                alias = left_folded.get(_casefold_key(canonical))
                if alias is None:
                    continue
                left_side.blocked.add(alias)
                right_side.blocked.add(canonical)
        for canonical in left_only:
            if canonical not in left_side.blocked:
                await process_one_sided(left_side, right_side, canonical)
        for canonical in right_only:
            if canonical not in right_side.blocked:
                await process_one_sided(right_side, left_side, canonical)
    else:
        case_insensitive = left_side.device.kind is DeviceKind.WINDOWS or right_side.device.kind is DeviceKind.WINDOWS

        def basename_key(canonical: CanonicalPath) -> str:
            name = canonical.path.value.name
            return name.lower() if case_insensitive else name

        left_groups: dict[str, list[CanonicalPath]] = defaultdict(list)
        right_groups: dict[str, list[CanonicalPath]] = defaultdict(list)
        for canonical in left_side.facts:
            if canonical not in left_side.blocked:
                left_groups[basename_key(canonical)].append(canonical)
        for canonical in right_side.facts:
            if canonical not in right_side.blocked:
                right_groups[basename_key(canonical)].append(canonical)
        for groups, side in ((left_groups, left_side), (right_groups, right_side)):
            for paths in groups.values():
                if len(paths) < 2:
                    continue
                names = {path.path.value.name for path in paths}
                reason = "case_collision" if len(names) > 1 and case_insensitive else "flat_collision"
                for canonical in paths:
                    side.blocked.add(canonical)
                    conflict = _make_conflict(
                        canonical,
                        left_id,
                        right_id,
                        (side.facts[canonical],) if side is left_side else (),
                        () if side is left_side else (side.facts[canonical],),
                        reason,
                    )
                    conflicts[_conflict_key(conflict)] = conflict
        shared = set(left_groups) & set(right_groups)
        for key in sorted(shared):
            left_paths = [path for path in left_groups[key] if path not in left_side.blocked]
            right_paths = [path for path in right_groups[key] if path not in right_side.blocked]
            if len(left_paths) != 1 or len(right_paths) != 1:
                continue
            await _resolve_same_path(
                left_paths[0],
                left_side,
                right_side,
                right_canonical=right_paths[0],
                conflict_path=left_paths[0],
                topology=topology,
                conflict_policy=conflict_policy,
                leader_id=leader_id,
                budget=budget,
                counts=counts,
                conflicts=conflicts,
                blockers=blockers,
            )
        for key in sorted(set(left_groups) - set(right_groups)):
            paths = [path for path in left_groups[key] if path not in left_side.blocked]
            if len(paths) == 1:
                await process_one_sided(left_side, right_side, paths[0])
        for key in sorted(set(right_groups) - set(left_groups)):
            paths = [path for path in right_groups[key] if path not in right_side.blocked]
            if len(paths) == 1:
                await process_one_sided(right_side, left_side, paths[0])

    for source_side, target_side, canonical in deferred:
        await make_copy(source_side, target_side, canonical)
    return actions, conflicts, previews, counts, blockers, issues


async def plan_scope(
    left_result: SnapshotResult,
    right_result: SnapshotResult,
    left_device: Device,
    right_device: Device,
    scope: ResolvedSyncScope,
    *,
    topology: SyncTopology,
    structure_mode: FileStructureMode = FileStructureMode.PRESERVE_TREE,
    leader_device_id: DeviceId | None = None,
    conflict_policy: str = "ask",
    audio_extensions: frozenset[str] | None = None,
    transports: Mapping[DeviceId, BaseDevice] | None = None,
    evidence_reader: TransportEvidenceReader | None = None,
    hashing_budget: HashingBudget | None = None,
    flat_proofs: Mapping[DeviceId, SnapshotResult] | None = None,
    config_context: Mapping[str, object] | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    id_factory: Callable[[], str] = lambda: uuid4().hex,
) -> FrozenSyncPlan:
    """Build the sealed dry plan for a frozen scope.

    The function never mutates a managed file. All device access is read-only
    targeted observation or bounded content hashing.
    """
    if (
        left_result.snapshot.device_id != left_device.device_id
        or right_result.snapshot.device_id != right_device.device_id
    ):
        raise SyncPlanningError("snapshots and device descriptors must have matching identities")
    if left_result.snapshot.kind is not left_device.kind or right_result.snapshot.kind is not right_device.kind:
        raise SyncPlanningError("snapshot and device platform kinds must match")
    if left_device.device_id == right_device.device_id:
        raise SyncPlanningError("sync requires two different devices")
    if left_device.kind is right_device.kind:
        raise SyncPlanningError("sync requires devices of different kinds")
    if topology is SyncTopology.BIDIRECTIONAL:
        if leader_device_id is not None:
            raise SyncPlanningError("bidirectional plans must not have a leader")
    else:
        expected = DeviceKind.WINDOWS if topology is SyncTopology.MASTER_PC else DeviceKind.ANDROID
        leader = (
            left_device
            if leader_device_id == left_device.device_id
            else right_device
            if leader_device_id == right_device.device_id
            else None
        )
        if leader is None or leader.kind is not expected:
            raise SyncPlanningError("master topology requires the configured leader of the matching kind")
    budget = hashing_budget or HashingBudget()
    reader = evidence_reader or TransportEvidenceReader()
    for item in scope.slots:
        if not item.left_roots and not item.right_roots:
            raise SyncPlanningError(f"scope slot {item.slot!r} is not configured on either device")
    transports = transports or {}
    actions: list[SyncAction] = []
    conflicts: dict[tuple[str, str, str, str, str], SyncConflict] = {}
    previews: list[SyncDeletePreview] = []
    counts = _MutableCounts()
    blockers: dict[tuple[str, str | None], SyncBlocker] = {}
    issues: list[SyncSideIssue] = []
    proofs = flat_proofs or {}
    left_prepared: dict[str, _SideFacts] = {}
    right_prepared: dict[str, _SideFacts] = {}
    for slot_scope in scope.pair_slots:
        left_expected = left_device.roots if scope.mode == "all" else slot_scope.left_roots
        right_expected = right_device.roots if scope.mode == "all" else slot_scope.right_roots
        left_ok = _coverage_structure_ok(left_result, left_device, left_expected, pair_mode=scope.mode == "pair")
        right_ok = _coverage_structure_ok(right_result, right_device, right_expected, pair_mode=scope.mode == "pair")
        if not left_ok or not right_ok:
            blockers[("invalid_coverage", slot_scope.slot)] = SyncBlocker("invalid_coverage", slot_scope.slot)
            if not left_ok:
                issues.append(SyncSideIssue(device_id=left_device.device_id, code="invalid_coverage", path=None))
            if not right_ok:
                issues.append(SyncSideIssue(device_id=right_device.device_id, code="invalid_coverage", path=None))
            continue
        try:
            left_side = await _prepare_side(
                left_result,
                left_device,
                slot_scope,
                left=True,
                pair_mode=scope.mode == "pair",
                audio_extensions=audio_extensions,
                transport=transports.get(left_device.device_id),
                budget=budget,
                conflicts=conflicts,
                left_id=left_device.device_id,
                right_id=right_device.device_id,
                proof=proofs.get(left_device.device_id) if structure_mode is FileStructureMode.FLAT else None,
            )
            right_side = await _prepare_side(
                right_result,
                right_device,
                slot_scope,
                left=False,
                pair_mode=scope.mode == "pair",
                audio_extensions=audio_extensions,
                transport=transports.get(right_device.device_id),
                budget=budget,
                conflicts=conflicts,
                left_id=left_device.device_id,
                right_id=right_device.device_id,
                proof=proofs.get(right_device.device_id) if structure_mode is FileStructureMode.FLAT else None,
            )
        except _InvalidCoverageError as exc:
            blockers[("invalid_coverage", slot_scope.slot)] = SyncBlocker("invalid_coverage", slot_scope.slot)
            issues.append(SyncSideIssue(device_id=exc.device_id, code="invalid_coverage", path=None))
            continue
        left_prepared[slot_scope.slot] = left_side
        right_prepared[slot_scope.slot] = right_side
        issues.extend(left_side.issues)
        issues.extend(right_side.issues)
        slot_actions, slot_conflicts, slot_previews, slot_counts, slot_blockers, slot_issues = await _plan_slot(
            slot_scope,
            left_side,
            right_side,
            left_id=left_device.device_id,
            right_id=right_device.device_id,
            topology=topology,
            leader_id=leader_device_id,
            structure_mode=structure_mode,
            conflict_policy=conflict_policy,
            reader=reader,
            budget=budget,
            flat_proofs=proofs,
            pair_mode=scope.mode == "pair",
        )
        actions.extend(slot_actions)
        conflicts.update(slot_conflicts)
        previews.extend(slot_previews)
        counts.metadata_match += slot_counts.metadata_match
        counts.content_match += slot_counts.content_match
        blockers.update(slot_blockers)
        issues.extend(slot_issues)
    actions, extra_conflicts = _filter_actions(
        actions, conflicts, previews, left_device, right_device, scope, structure_mode
    )
    for conflict in extra_conflicts:
        conflicts[_conflict_key(conflict)] = conflict
    actions.sort(key=lambda action: _action_sort_key(action, left_device, right_device))
    previews.sort(key=lambda item: (item.path.slot, str(item.path.path.value), item.target.location.device_id.value))
    ordered_conflicts = tuple(
        sorted(
            conflicts.values(),
            key=lambda item: (
                item.path.slot,
                str(item.path.path.value),
                item.reason,
                tuple(
                    sorted(path_key(left_device.kind, evidence.location.raw_path) for evidence in item.left_evidence)
                ),
                tuple(
                    sorted(path_key(right_device.kind, evidence.location.raw_path) for evidence in item.right_evidence)
                ),
            ),
        )
    )
    left_fp = _side_fingerprint(left_prepared, scope, left=True, device=left_device)
    right_fp = _side_fingerprint(right_prepared, scope, left=False, device=right_device)
    config_fp = _config_fingerprint(
        scope,
        left_device,
        right_device,
        topology,
        structure_mode,
        leader_device_id,
        conflict_policy,
        audio_extensions,
        config_context,
    )
    complete = (
        not blockers
        and all(side.complete for side in (*left_prepared.values(), *right_prepared.values()))
        and all(proof.snapshot.complete and not proof.issues for proof in proofs.values())
    )
    issue_tuple = tuple(
        sorted(
            {(issue.device_id.value, issue.code, issue.path or ""): issue for issue in issues}.values(),
            key=lambda issue: (issue.device_id.value, issue.code, issue.path or ""),
        )
    )
    blocker_tuple = tuple(sorted(blockers.values(), key=lambda blocker: (blocker.code, blocker.slot or "")))
    plan_id = id_factory()
    if len(plan_id) != 32 or any(char not in "0123456789abcdef" for char in plan_id):
        raise SyncPlanningError("plan id factory must produce 32 lowercase hex characters")
    created_at = clock()
    if created_at.utcoffset() is None:
        raise SyncPlanningError("plan clock must return a timezone-aware datetime")
    sealed_counts = SyncCounts(metadata_match=counts.metadata_match, content_match=counts.content_match)
    plan = FrozenSyncPlan(
        topology=topology,
        actions=tuple(actions),
        conflicts=ordered_conflicts,
        plan_id=plan_id,
        created_at=created_at.astimezone(UTC),
        left_device_id=left_device.device_id,
        right_device_id=right_device.device_id,
        leader_device_id=leader_device_id,
        structure_mode=structure_mode,
        scope=scope,
        config_fingerprint=config_fp,
        left_fingerprint=left_fp,
        right_fingerprint=right_fp,
        plan_fingerprint="0" * 64,
        observations_complete=complete,
        issues=issue_tuple,
        blockers=blocker_tuple,
        counts=sealed_counts,
        delete_previews=tuple(previews),
        algorithm_version=2,
    )
    return replace(plan, plan_fingerprint=compute_plan_fingerprint(plan))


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


class SyncTaskExecutor:
    """Runtime adapter between the task manager, scope resolver and executor.

    Planning resolves the frozen scope from the current YAML pairs, acquires two
    typed leases in a deterministic order, observes both sides, optionally
    proves the Android flat space, and builds a sealed plan with the preallocated
    plan id. Apply re-checks the current config/scope before the first mutation
    and delegates to the create-only executor.
    """

    def __init__(
        self,
        registry: DeviceRegistryProtocol,
        transports: DeviceTransportProviderProtocol,
        pairs: DirectoryPairsConfig,
        uow_factory: TaskUnitOfWorkFactory,
        *,
        topology: SyncTopology,
        structure_mode: FileStructureMode,
        leader_device_id: DeviceId | None,
        conflict_policy: str,
        audio_extensions: frozenset[str] | None,
        temp_root: Path | None = None,
        max_cache_bytes: int = 1024 * 1024 * 1024,
    ) -> None:
        self._registry = registry
        self._transports = transports
        self._pairs = pairs
        self._uow_factory = uow_factory
        self._topology = topology
        self._structure_mode = structure_mode
        self._leader_device_id = leader_device_id
        self._conflict_policy = conflict_policy
        self._audio_extensions = audio_extensions
        self._temp_root = temp_root
        self._max_cache_bytes = max_cache_bytes

    async def prepare(
        self,
        left: DeviceEntry,
        right: DeviceEntry,
        *,
        slot: str | None,
        pair_id: str | None,
        plan_id: str,
    ) -> SyncTaskContext:
        left_device = _entry_device(left)
        right_device = _entry_device(right)
        if self._topology is SyncTopology.BIDIRECTIONAL:
            if self._leader_device_id is not None:
                raise InvalidRequestError("bidirectional sync must not have a leader")
        else:
            expected_kind = DeviceKind.WINDOWS if self._topology is SyncTopology.MASTER_PC else DeviceKind.ANDROID
            if self._leader_device_id not in (left_device.device_id, right_device.device_id):
                raise InvalidRequestError("sync leader must be one of the selected devices")
            leader = left_device if self._leader_device_id == left_device.device_id else right_device
            if leader.kind is not expected_kind:
                raise InvalidRequestError("sync leader kind does not match the topology")
        if self._conflict_policy not in (
            "ask",
            "newest",
            left_device.device_id.value,
            right_device.device_id.value,
        ):
            raise InvalidRequestError("conflict policy must be ask, newest or a selected device id")
        scope = resolve_sync_scope(left_device, right_device, self._pairs, slot=slot, pair_id=pair_id)
        fingerprint = self._config_fingerprint(scope, left, right)
        return SyncTaskContext(
            left_device_id=left_device.device_id,
            right_device_id=right_device.device_id,
            topology=self._topology.value,
            structure_mode=self._structure_mode.value,
            leader_device_id=self._leader_device_id,
            pair_id=scope.pair_id,
            slot=scope.slot,
            plan_id=plan_id,
            source_fingerprint=None,
            target_fingerprint=None,
            config_fingerprint=fingerprint,
            algorithm_version=2,
        )

    async def plan(
        self,
        context: SyncTaskContext,
        left: DeviceEntry,
        right: DeviceEntry,
        *,
        on_progress: Callable[[SyncTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> SyncPlanOutcome:
        left_device = _entry_device(left)
        right_device = _entry_device(right)
        scope = resolve_sync_scope(
            left_device,
            right_device,
            self._pairs,
            slot=context.slot,
            pair_id=context.pair_id,
        )
        if self._config_fingerprint(scope, left, right) != context.config_fingerprint:
            raise SyncPlanningError("sync configuration changed while the task was queued")
        if is_stopping():
            raise asyncio.CancelledError
        leases: list[TransportLeaseProtocol] = []
        try:
            left_lease = await self._transports.acquire(left)
            leases.append(left_lease)
            right_lease = await self._transports.acquire(right)
            leases.append(right_lease)
            provider = ScopeSnapshotProvider()
            left_result = await provider.snapshot(left_lease.device, left_device, scope)
            right_result = await provider.snapshot(right_lease.device, right_device, scope)
            if is_stopping():
                raise asyncio.CancelledError
            proofs: dict[DeviceId, SnapshotResult] = {}
            if self._structure_mode is FileStructureMode.FLAT:
                for device, transport, left_side in (
                    (left_device, left_lease.device, True),
                    (right_device, right_lease.device, False),
                ):
                    if not isinstance(transport, FlatProofDeviceProtocol):
                        continue
                    roots = tuple(
                        root
                        for slot_scope in scope.slots
                        for root in (slot_scope.left_roots if left_side else slot_scope.right_roots)
                    )
                    if roots:
                        proofs[device.device_id] = await transport.take_flat_proof(roots)
            plan = await plan_scope(
                left_result,
                right_result,
                left_device,
                right_device,
                scope,
                topology=self._topology,
                structure_mode=self._structure_mode,
                leader_device_id=self._leader_device_id,
                conflict_policy=self._conflict_policy,
                audio_extensions=self._audio_extensions,
                transports={left_device.device_id: left_lease.device, right_device.device_id: right_lease.device},
                flat_proofs=proofs,
                config_context=self._entry_context(left, right),
                id_factory=lambda: context.plan_id,
            )
            on_progress(
                SyncTaskProgress(
                    actions_total=len(plan.actions),
                    conflicts=len(plan.conflicts),
                )
            )
            return SyncPlanOutcome(plan=plan, apply_available=not plan.blockers)
        finally:
            for lease in reversed(leases):
                with contextlib.suppress(BaseException):
                    await lease.aclose()

    async def apply(
        self,
        stored: StoredSyncPlan,
        *,
        task_id: TaskId,
        on_progress: Callable[[SyncTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> SyncApplyOutcome:
        plan = stored.plan
        left_entry = self._registry.get(plan.left_device_id)
        right_entry = self._registry.get(plan.right_device_id)
        left_device = _entry_device(left_entry)
        right_device = _entry_device(right_entry)
        try:
            scope = resolve_sync_scope(
                left_device,
                right_device,
                self._pairs,
                slot=plan.scope.slot,
                pair_id=plan.scope.pair_id,
            )
        except Exception as exc:
            return SyncApplyOutcome(
                delete_previews=tuple(
                    f"{preview.path.slot}/{preview.path.path.value}" for preview in plan.delete_previews
                ),
                requires_new_plan=True,
                error=TaskError("sync_stale_plan", f"sync scope is no longer valid: {type(exc).__name__}"),
            )
        if self._config_fingerprint(scope, left_entry, right_entry) != plan.config_fingerprint:
            return SyncApplyOutcome(
                delete_previews=tuple(
                    f"{preview.path.slot}/{preview.path.path.value}" for preview in plan.delete_previews
                ),
                requires_new_plan=True,
                error=TaskError("sync_stale_plan", "sync configuration changed since the plan was created"),
            )
        context = SyncTaskContext(
            left_device_id=plan.left_device_id,
            right_device_id=plan.right_device_id,
            topology=plan.topology.value,
            structure_mode=plan.structure_mode.value,
            leader_device_id=plan.leader_device_id,
            pair_id=plan.scope.pair_id,
            slot=plan.scope.slot,
            plan_id=plan.plan_id,
            source_fingerprint=plan.left_fingerprint,
            target_fingerprint=plan.right_fingerprint,
            config_fingerprint=plan.config_fingerprint,
            algorithm_version=2,
        )
        try:
            revalidated = await self.plan(
                context,
                left_entry,
                right_entry,
                on_progress=lambda progress: None,
                is_stopping=lambda: False,
            )
        except Exception as exc:
            return SyncApplyOutcome(
                delete_previews=tuple(
                    f"{preview.path.slot}/{preview.path.path.value}" for preview in plan.delete_previews
                ),
                requires_new_plan=True,
                error=TaskError("sync_plan_invalid", f"dry plan cannot be revalidated: {type(exc).__name__}"),
            )
        if (
            revalidated.plan.plan_fingerprint != plan.plan_fingerprint
            or revalidated.plan.left_fingerprint != plan.left_fingerprint
            or revalidated.plan.right_fingerprint != plan.right_fingerprint
            or revalidated.plan.config_fingerprint != plan.config_fingerprint
        ):
            return SyncApplyOutcome(
                delete_previews=tuple(
                    f"{preview.path.slot}/{preview.path.path.value}" for preview in plan.delete_previews
                ),
                requires_new_plan=True,
                error=TaskError("sync_stale_plan", "observations changed since the plan was created"),
            )
        executor = SyncExecutor(
            self._registry,
            self._transports,
            self._uow_factory,
            temp_root=self._temp_root,
            max_cache_bytes=self._max_cache_bytes,
        )
        return await executor.apply(
            stored,
            task_id=task_id,
            on_progress=on_progress,
            is_stopping=is_stopping,
        )

    async def inspect(self, plan_id: str) -> tuple[StoredSyncPlan, tuple[SyncStepRecord, ...]]:
        """Read-only targeted observation of uncertain steps; never replays."""
        async with self._uow_factory() as uow:
            stored = await uow.sync.get(plan_id)
            steps = await uow.sync.list_steps(plan_id)
        if stored is None:
            raise SyncPlanNotFoundError(f"unknown or unusable sync plan: {plan_id}")
        uncertain = [step for step in steps if step.state is SyncStepState.UNCERTAIN]
        if not uncertain or stored.apply_task_id is None:
            return stored, steps
        plan = stored.plan
        observations: dict[int, SyncRecoveryObservation] = {}
        leases: list[TransportLeaseProtocol] = []
        try:
            left_entry = self._registry.get(plan.left_device_id)
            right_entry = self._registry.get(plan.right_device_id)
            left_device = _entry_device(left_entry)
            right_device = _entry_device(right_entry)
            scope = resolve_sync_scope(
                left_device,
                right_device,
                self._pairs,
                slot=plan.scope.slot,
                pair_id=plan.scope.pair_id,
            )
            if self._config_fingerprint(scope, left_entry, right_entry) != plan.config_fingerprint:
                observations = {step.action_index: SyncRecoveryObservation.UNKNOWN for step in uncertain}
            else:
                left_lease = await self._transports.acquire(left_entry)
                leases.append(left_lease)
                right_lease = await self._transports.acquire(right_entry)
                leases.append(right_lease)
                reader = TransportEvidenceReader()
                for step in uncertain:
                    action = plan.actions[step.action_index]
                    observations[step.action_index] = await self._inspect_action(
                        reader,
                        action,
                        left_device,
                        left_lease.device,
                        right_device,
                        right_lease.device,
                    )
        except Exception:
            observations = {step.action_index: SyncRecoveryObservation.UNKNOWN for step in uncertain}
        finally:
            for lease in reversed(leases):
                with contextlib.suppress(BaseException):
                    await lease.aclose()
        async with self._uow_factory() as uow:
            for index, observation in observations.items():
                await uow.sync.record_observation(plan.plan_id, index, observation)
            await uow.commit()
            stored = await uow.sync.get(plan_id)
            steps = await uow.sync.list_steps(plan_id)
        if stored is None:
            raise SyncPlanNotFoundError(f"unknown or unusable sync plan: {plan_id}")
        return stored, steps

    async def _inspect_action(
        self,
        reader: TransportEvidenceReader,
        action: SyncAction,
        left_device: Device,
        left_transport: BaseDevice,
        right_device: Device,
        right_transport: BaseDevice,
    ) -> SyncRecoveryObservation:
        source = action.source
        assert source is not None
        if source.device_id == left_device.device_id:
            source_device, source_transport = left_device, left_transport
        else:
            source_device, source_transport = right_device, right_transport
        if action.target.device_id == left_device.device_id:
            target_device, target_transport = left_device, left_transport
        else:
            target_device, target_transport = right_device, right_transport
        try:
            source_observed = await reader.observe(source_transport, source_device, (source,))
            target_observed = await reader.observe(target_transport, target_device, (action.target,))
        except SyncEvidenceError:
            return SyncRecoveryObservation.UNKNOWN
        target = target_observed[0]
        if target is not None:
            expected_modified = action.expected_modified_at
            assert expected_modified is not None
            if target.size == action.expected_size and int(target.modified_at.timestamp()) == int(
                expected_modified.timestamp()
            ):
                return SyncRecoveryObservation.MATCHES_EXPECTED
            return SyncRecoveryObservation.DIVERGENT
        if source_observed[0] is None:
            return SyncRecoveryObservation.UNKNOWN
        return SyncRecoveryObservation.ABSENT_NOW

    def _entry_context(self, left: DeviceEntry, right: DeviceEntry) -> dict[str, object]:
        return {
            "left_fingerprint": left.fingerprint,
            "right_fingerprint": right.fingerprint,
            "left_serial": left.serial,
            "right_serial": right.serial,
            "left_options": asdict(left.options),
            "right_options": asdict(right.options),
        }

    def _config_fingerprint(
        self,
        scope: ResolvedSyncScope,
        left: DeviceEntry,
        right: DeviceEntry,
    ) -> str:
        return _config_fingerprint(
            scope,
            _entry_device(left),
            _entry_device(right),
            self._topology,
            self._structure_mode,
            self._leader_device_id,
            self._conflict_policy,
            self._audio_extensions,
            self._entry_context(left, right),
        )


def _entry_device(entry: DeviceEntry) -> Device:
    if not entry.enabled or entry.device is None or entry.config_error is not None:
        raise SyncPlanningError(f"device {entry.device_id.value!r} is not runnable")
    return entry.device


__all__ = [
    "SyncPlanner",
    "SyncPlanningError",
    "SyncService",
    "SyncTaskExecutor",
    "TransportSnapshotProvider",
    "plan_to_dict",
    "snapshot_fingerprint",
]
