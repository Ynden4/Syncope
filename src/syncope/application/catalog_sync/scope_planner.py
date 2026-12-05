"""Scope-aware dry synchronization planning and stable plan projection."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import PurePosixPath
from uuid import uuid4

from syncope.application.catalog_sync.codec import compute_plan_fingerprint
from syncope.application.catalog_sync.planner import SyncPlanningError, _InvalidCoverageError
from syncope.application.catalog_sync.scope_conflicts import _filter_actions
from syncope.application.catalog_sync.scope_evidence import (
    _casefold_key,
    _conflict_key,
    _coverage_ok,
    _coverage_structure_ok,
    _exact_target_absent,
    _make_conflict,
    _MutableCounts,
    _prepare_side,
    _prove_absent,
    _resolve_same_path,
    _scope_slot_roots,
    _SideFacts,
)
from syncope.application.catalog_sync.scope_fingerprint import _action_sort_key, _config_fingerprint, _side_fingerprint
from syncope.application.evidence import HashingBudget, TransportEvidenceReader
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot, path_key
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.paths.models import CanonicalPath, RelativePath
from syncope.domain.paths.normalize import location_in_root
from syncope.domain.snapshots.models import (
    DeviceSnapshot,
    SnapshotResult,
    SnapshotScopeKind,
)
from syncope.domain.sync.models import (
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
    SyncSideIssue,
    SyncSlotScope,
    SyncTopology,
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


def _target_root_for(slot_scope: SyncSlotScope, side: _SideFacts, left_id: DeviceId) -> DeviceRoot | None:
    return slot_scope.left_target if side.device.device_id == left_id else slot_scope.right_target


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


__all__ = ["ScopeSnapshotProvider", "plan_scope"]
