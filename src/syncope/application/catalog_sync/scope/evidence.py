"""Snapshot fact extraction, mirror reconciliation and targeted absence probes."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime

from syncope.application.catalog_sync.errors import InvalidCoverageError
from syncope.application.errors import SyncEvidenceError, SyncHashError
from syncope.application.evidence import (
    HashingBudget,
    TransportEvidenceReader,
    full_sha256,
)
from syncope.domain.devices.models import (
    Device,
    DeviceId,
    DeviceKind,
    DeviceRoot,
    RootRole,
    device_path,
    path_key,
)
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.paths.models import CanonicalPath, DeviceLocation
from syncope.domain.paths.normalize import location_in_root, to_canonical
from syncope.domain.snapshots.models import (
    SnapshotResult,
    SnapshotScopeKind,
    TrackSnapshot,
)
from syncope.domain.sync.models import (
    FileEvidence,
    SyncBlocker,
    SyncConflict,
    SyncSideIssue,
    SyncSlotScope,
    SyncTopology,
)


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
    best: DeviceRoot | None = None
    best_parts = -1
    for root in device.roots:
        if root.slot != canonical.slot:
            continue
        try:
            location = location_in_root(canonical, device, root)
        except Exception:
            continue
        if to_canonical(location, device) == canonical:
            root_parts = len(device_path(device.kind, root.raw).parts)
            if root_parts > best_parts:
                best = root
                best_parts = root_parts
    return best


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
            raise InvalidCoverageError(device.device_id)
        if canonical.slot != slot_scope.slot:
            continue
        owner = _owner_root(device, canonical)
        if owner is None or RootRole.TRACKS not in owner.roles:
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


__all__ = [
    "_SideFacts",
    "_casefold_key",
    "_prepare_side",
]
