"""Stable fingerprints for sync scope configuration and sealed plans."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping

from syncope.application.catalog_sync.scope_evidence import _scope_slot_roots, _seconds, _SideFacts
from syncope.application.evidence import HashingBudget
from syncope.domain.devices.models import Device, DeviceId, path_key
from syncope.domain.sync.models import (
    FileStructureMode,
    ResolvedSyncScope,
    SyncAction,
    SyncBlocker,
    SyncConflict,
    SyncCounts,
    SyncDeletePreview,
    SyncSideIssue,
    SyncTopology,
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
            "target": None if left.target_root is None else path_key(left.kind, left.target_root.raw),
        },
        "right": {
            "id": right.device_id.value,
            "kind": right.kind.value,
            "roots": sorted((root.slot, path_key(right.kind, root.raw)) for root in right.roots),
            "excluded": sorted((root.slot, path_key(right.kind, root.raw)) for root in right.excluded),
            "target": None if right.target_root is None else path_key(right.kind, right.target_root.raw),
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


__all__ = [
    "_action_sort_key",
    "_config_fingerprint",
    "_side_fingerprint",
]
