"""Strict canonical JSON codec for sealed sync plans (ADR-0030).

Schema v1 is intentionally narrower than the domain model: only COPY actions
are executable, every path is a `(slot, relative_path)` or a concrete device
location, and unknown/missing/duplicate keys are refused. Encoding uses
`ensure_ascii=True`, sorted keys and compact separators. The plan digest covers
the wire except `plan_id`, `created_at` and `plan_fingerprint`.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, cast

from syncope.application.catalog_sync.errors import SyncArtifactError
from syncope.application.codec_support import dumps_json
from syncope.domain.devices.models import DeviceId, DeviceKind, DeviceRoot, path_key
from syncope.domain.paths.models import CanonicalPath, DeviceLocation, RelativePath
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
    SyncFileDelete,
    SyncSideIssue,
    SyncSlotScope,
    SyncTopology,
)

SCHEMA_VERSION = 1
SCHEMA_VERSION_V2 = 2
ALGORITHM_VERSION = 2
ALGORITHM_VERSION_V2 = 3
MAX_ARTIFACT_BYTES = 32 * 1024 * 1024
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
_REASONS = frozenset(
    {
        "missing_peer_scope",
        "missing_target_root",
        "mirror_mismatch",
        "case_collision",
        "flat_collision",
        "invalid_target",
        "target_collision",
        "occupied_target",
        "content_unverified",
        "absence_unproven",
        "target_unverified",
    }
)
_RESOLUTIONS = frozenset({"unresolved", "preferred_blocked"})
_TOP_KEYS_V1 = frozenset(
    {
        "schema_version",
        "algorithm_version",
        "plan_id",
        "created_at",
        "left_device_id",
        "right_device_id",
        "leader_device_id",
        "topology",
        "structure_mode",
        "scope",
        "config_fingerprint",
        "left_fingerprint",
        "right_fingerprint",
        "plan_fingerprint",
        "observations_complete",
        "issues",
        "blockers",
        "counts",
        "actions",
        "conflicts",
        "delete_previews",
    }
)
_TOP_KEYS_V2 = _TOP_KEYS_V1 | {"delete_actions"}
_MAX_TEXT = 4096


def _fail(message: str) -> None:
    raise SyncArtifactError(message)


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _fail(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> Any:
    _fail(f"non-finite JSON number is not allowed: {value}")


def _parse(data: bytes | str) -> Any:
    if isinstance(data, bytes):
        if len(data) > MAX_ARTIFACT_BYTES:
            _fail("plan artifact exceeds the 32 MiB limit")
        try:
            text = data.decode("utf-8", "strict")
        except UnicodeDecodeError as exc:
            raise SyncArtifactError("plan payload is not valid UTF-8") from exc
    elif isinstance(data, str):
        if len(data.encode("utf-8")) > MAX_ARTIFACT_BYTES:
            _fail("plan artifact exceeds the 32 MiB limit")
        text = data
    try:
        return json.loads(
            text,
            object_pairs_hook=_no_duplicates,
            parse_constant=_reject_constant,
        )
    except SyncArtifactError:
        raise
    except (ValueError, RecursionError) as exc:
        raise SyncArtifactError(f"plan payload is not valid JSON: {exc}") from exc


def _obj(value: Any, name: str, keys: frozenset[str]) -> dict[str, Any]:
    if type(value) is not dict:
        _fail(f"{name} must be an Any")
    actual = frozenset(value)
    if actual != keys:
        missing = sorted(keys - actual)
        unknown = sorted(actual - keys)
        _fail(f"{name} has invalid keys (missing={missing}, unknown={unknown})")
    return cast(dict[str, Any], value)


def _text(value: Any, name: str, *, max_length: int = _MAX_TEXT) -> str:
    if type(value) is not str or not value or len(value) > max_length:
        _fail(f"{name} must be a non-empty string of at most {max_length} characters")
    if any(ord(char) < 32 for char in value):
        _fail(f"{name} contains control characters")
    return cast(str, value)


def _optional_text(value: Any, name: str) -> str | None:
    if value is None:
        return None
    return _text(value, name)


def _int(value: Any, name: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        _fail(f"{name} must be an integer >= {minimum}")
    return cast(int, value)


def _bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        _fail(f"{name} must be a boolean")
    return cast(bool, value)


def _list(value: Any, name: str) -> list[Any]:
    if type(value) is not list:
        _fail(f"{name} must be an array")
    return cast(list[Any], value)


def _digest(value: Any, name: str) -> str:
    if type(value) is not str or _HEX64.fullmatch(value) is None:
        _fail(f"{name} must be a lowercase SHA-256 digest")
    return cast(str, value)


def _plan_id(value: Any) -> str:
    if type(value) is not str or _HEX32.fullmatch(value) is None:
        _fail("plan_id must be 32 lowercase hex characters")
    return cast(str, value)


def _timestamp(value: Any, name: str) -> datetime:
    if type(value) is not str or _TIMESTAMP.fullmatch(value) is None:
        _fail(f"{name} must use YYYY-MM-DDTHH:MM:SS.ffffffZ")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except ValueError as exc:
        raise SyncArtifactError(f"{name} is not a valid timestamp") from exc
    return parsed


def _format_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _device_path(value: Any, name: str) -> str:
    text = _text(value, name)
    windows = PureWindowsPath(text)
    posix = PurePosixPath(text)
    if not (windows.is_absolute() or posix.is_absolute()) or ".." in windows.parts or ".." in posix.parts:
        _fail(f"{name} must be an absolute device path without traversal")
    return text


def _relative(value: Any, name: str) -> str:
    text = _text(value, name)
    if text.startswith("/") or "\\" in text:
        _fail(f"{name} must be a relative POSIX path")
    parts = PurePosixPath(text).parts
    if not parts or any(part in (".", "..") for part in parts):
        _fail(f"{name} must be a non-empty relative path without traversal")
    return text


def _device_id(value: Any, name: str) -> DeviceId:
    return DeviceId(_text(value, name, max_length=128))


def _canonical_path(value: Any, name: str) -> CanonicalPath:
    payload = _obj(value, name, frozenset({"slot", "relative_path"}))
    return CanonicalPath(
        _text(payload["slot"], f"{name}.slot", max_length=128),
        RelativePath(PurePosixPath(_relative(payload["relative_path"], f"{name}.relative_path"))),
    )


def _location(value: Any, name: str) -> DeviceLocation:
    payload = _obj(value, name, frozenset({"device_id", "path"}))
    return DeviceLocation(
        _device_id(payload["device_id"], f"{name}.device_id"),
        _device_path(payload["path"], f"{name}.path"),
    )


def _evidence(value: Any, name: str) -> FileEvidence:
    payload = _obj(value, name, frozenset({"location", "size", "modified_at", "sha256"}))
    digest = payload["sha256"]
    if digest is not None:
        digest = _digest(digest, f"{name}.sha256")
    return FileEvidence(
        location=_location(payload["location"], f"{name}.location"),
        size=_int(payload["size"], f"{name}.size"),
        modified_at=_timestamp(payload["modified_at"], f"{name}.modified_at"),
        sha256=digest,
    )


def _norm_raw(raw: str) -> str:
    kind = DeviceKind.WINDOWS if PureWindowsPath(raw).drive else DeviceKind.ANDROID
    return path_key(kind, raw)


def _path_payload(path: CanonicalPath) -> dict[str, str]:
    return {"slot": path.slot, "relative_path": str(path.path.value)}


def _location_payload(location: DeviceLocation) -> dict[str, str]:
    return {"device_id": location.device_id.value, "path": location.raw_path}


def _evidence_payload(evidence: FileEvidence) -> dict[str, Any]:
    return {
        "location": _location_payload(evidence.location),
        "size": evidence.size,
        "modified_at": _format_timestamp(evidence.modified_at),
        "sha256": evidence.sha256,
    }


def _scope_payload(scope: ResolvedSyncScope) -> dict[str, Any]:
    return {
        "mode": scope.mode,
        "pair_id": scope.pair_id,
        "slot": scope.slot,
        "slots": [
            {
                "slot": item.slot,
                "left_roots": sorted(root.raw for root in item.left_roots),
                "right_roots": sorted(root.raw for root in item.right_roots),
                "left_target": None if item.left_target is None else item.left_target.raw,
                "right_target": None if item.right_target is None else item.right_target.raw,
            }
            for item in scope.pair_slots
        ],
    }


def _action_payload(action: SyncAction) -> dict[str, Any]:
    source = action.source
    assert source is not None
    return {
        "kind": action.kind.value,
        "path": _path_payload(action.path),
        "source": _location_payload(source),
        "target": _location_payload(action.target),
        "expected_size": action.expected_size,
        "expected_modified_at": None
        if action.expected_modified_at is None
        else _format_timestamp(action.expected_modified_at),
        "expected_sha256": action.expected_sha256,
    }


def _conflict_payload(conflict: SyncConflict) -> dict[str, Any]:
    return {
        "path": _path_payload(conflict.path),
        "left": conflict.left.value,
        "right": conflict.right.value,
        "left_evidence": [_evidence_payload(item) for item in conflict.left_evidence],
        "right_evidence": [_evidence_payload(item) for item in conflict.right_evidence],
        "reason": conflict.reason,
        "resolution": conflict.resolution,
        "preferred_device_id": None if conflict.preferred_device_id is None else conflict.preferred_device_id.value,
    }


def _preview_payload(preview: SyncDeletePreview) -> dict[str, Any]:
    return {
        "path": _path_payload(preview.path),
        "target": _evidence_payload(preview.target),
        "leader_device_id": preview.leader_device_id.value,
        "proof": preview.proof,
    }


def _delete_payload(delete: SyncFileDelete) -> dict[str, Any]:
    return {
        "path": _path_payload(delete.path),
        "target": _evidence_payload(delete.target),
        "leader_device_id": delete.leader_device_id.value,
        "proof": delete.proof,
    }


def _issue_payload(issue: SyncSideIssue) -> dict[str, Any]:
    return {"device_id": issue.device_id.value, "code": issue.code, "path": issue.path}


def _blocker_payload(blocker: SyncBlocker) -> dict[str, Any]:
    return {"code": blocker.code, "slot": blocker.slot}


def _action_key(action: SyncAction) -> tuple[Any, ...]:
    source = action.source
    assert source is not None
    return (
        action.path.slot,
        str(action.path.path.value),
        source.device_id.value,
        _norm_raw(source.raw_path),
        action.target.device_id.value,
        _norm_raw(action.target.raw_path),
    )


def _conflict_key(conflict: SyncConflict) -> tuple[Any, ...]:
    return (
        conflict.path.slot,
        str(conflict.path.path.value),
        conflict.reason,
        conflict.left.value,
        conflict.right.value,
        tuple(sorted((_norm_raw(item.location.raw_path), item.size) for item in conflict.left_evidence)),
        tuple(sorted((_norm_raw(item.location.raw_path), item.size) for item in conflict.right_evidence)),
    )


def _preview_key(preview: SyncDeletePreview) -> tuple[Any, ...]:
    return (
        preview.path.slot,
        str(preview.path.path.value),
        preview.target.location.device_id.value,
        _norm_raw(preview.target.location.raw_path),
    )


def _delete_key(delete: SyncFileDelete) -> tuple[Any, ...]:
    return (
        delete.path.slot,
        str(delete.path.path.value),
        delete.target.location.device_id.value,
        _norm_raw(delete.target.location.raw_path),
    )


def canonical_payload(plan: FrozenSyncPlan) -> dict[str, Any]:
    """Wire payload without `plan_id`, `created_at` and `plan_fingerprint`."""
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION_V2 if plan.algorithm_version == ALGORITHM_VERSION_V2 else SCHEMA_VERSION,
        "algorithm_version": plan.algorithm_version,
        "left_device_id": plan.left_device_id.value,
        "right_device_id": plan.right_device_id.value,
        "leader_device_id": None if plan.leader_device_id is None else plan.leader_device_id.value,
        "topology": plan.topology.value,
        "structure_mode": plan.structure_mode.value,
        "scope": _scope_payload(plan.scope),
        "config_fingerprint": plan.config_fingerprint,
        "left_fingerprint": plan.left_fingerprint,
        "right_fingerprint": plan.right_fingerprint,
        "observations_complete": plan.observations_complete,
        "issues": [
            _issue_payload(issue)
            for issue in sorted(plan.issues, key=lambda item: (item.device_id.value, item.code, item.path or ""))
        ],
        "blockers": [
            _blocker_payload(blocker)
            for blocker in sorted(plan.blockers, key=lambda item: (item.code, item.slot or ""))
        ],
        "counts": {
            "metadata_match": plan.counts.metadata_match,
            "content_match": plan.counts.content_match,
        },
        "actions": [_action_payload(action) for action in sorted(plan.actions, key=_action_key)],
        "conflicts": [_conflict_payload(conflict) for conflict in sorted(plan.conflicts, key=_conflict_key)],
        "delete_previews": [_preview_payload(preview) for preview in sorted(plan.delete_previews, key=_preview_key)],
    }
    if plan.algorithm_version == ALGORITHM_VERSION_V2:
        payload["delete_actions"] = [_delete_payload(delete) for delete in sorted(plan.delete_actions, key=_delete_key)]
    return payload


def _fingerprint_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize physical path spellings and array order for the semantic digest."""
    normalized = cast(
        dict[str, Any],
        json.loads(
            dumps_json(
                payload,
                ensure_ascii=True,
                sort_keys=False,
                separators=(", ", ": "),
                allow_nan=False,
            )
        ),
    )
    scope = normalized["scope"]
    scope["slots"] = sorted(scope["slots"], key=lambda item: item["slot"])
    for item in scope["slots"]:
        item["left_roots"] = sorted(_norm_raw(raw) for raw in item["left_roots"])
        item["right_roots"] = sorted(_norm_raw(raw) for raw in item["right_roots"])
        item["left_target"] = None if item["left_target"] is None else _norm_raw(item["left_target"])
        item["right_target"] = None if item["right_target"] is None else _norm_raw(item["right_target"])
    for action in normalized["actions"]:
        action["source"]["path"] = _norm_raw(action["source"]["path"])
        action["target"]["path"] = _norm_raw(action["target"]["path"])
    normalized["actions"] = sorted(
        normalized["actions"],
        key=lambda item: (
            item["path"]["slot"],
            item["path"]["relative_path"],
            item["source"]["device_id"],
            item["source"]["path"],
            item["target"]["device_id"],
            item["target"]["path"],
        ),
    )
    for conflict in normalized["conflicts"]:
        for side in ("left_evidence", "right_evidence"):
            for evidence in conflict[side]:
                evidence["location"]["path"] = _norm_raw(evidence["location"]["path"])
            conflict[side] = sorted(
                conflict[side],
                key=lambda item: (
                    item["location"]["device_id"],
                    item["location"]["path"],
                    item["size"],
                    item["sha256"] or "",
                ),
            )
    normalized["conflicts"] = sorted(
        normalized["conflicts"],
        key=lambda item: (
            item["path"]["slot"],
            item["path"]["relative_path"],
            item["reason"],
            item["left"],
            item["right"],
            tuple((entry["location"]["device_id"], entry["location"]["path"]) for entry in item["left_evidence"]),
            tuple((entry["location"]["device_id"], entry["location"]["path"]) for entry in item["right_evidence"]),
        ),
    )
    for preview in normalized["delete_previews"]:
        preview["target"]["location"]["path"] = _norm_raw(preview["target"]["location"]["path"])
    normalized["delete_previews"] = sorted(
        normalized["delete_previews"],
        key=lambda item: (
            item["path"]["slot"],
            item["path"]["relative_path"],
            item["target"]["location"]["device_id"],
            item["target"]["location"]["path"],
        ),
    )
    normalized["issues"] = sorted(
        normalized["issues"],
        key=lambda item: (item["device_id"], item["code"], item["path"] or ""),
    )
    normalized["blockers"] = sorted(normalized["blockers"], key=lambda item: (item["code"], item["slot"] or ""))
    if "delete_actions" in normalized:
        for delete in normalized["delete_actions"]:
            delete["target"]["location"]["path"] = _norm_raw(delete["target"]["location"]["path"])
        normalized["delete_actions"] = sorted(
            normalized["delete_actions"],
            key=lambda item: (
                item["path"]["slot"],
                item["path"]["relative_path"],
                item["target"]["location"]["device_id"],
                item["target"]["location"]["path"],
            ),
        )
    return normalized


def _canonical_json(payload: Any) -> str:
    return dumps_json(
        payload,
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def compute_plan_fingerprint(plan: FrozenSyncPlan) -> str:
    """SHA-256 of the normalized canonical payload."""
    return hashlib.sha256(_canonical_json(_fingerprint_payload(canonical_payload(plan))).encode("utf-8")).hexdigest()


def encode_plan(plan: FrozenSyncPlan) -> str:
    """Encode a sealed plan; refuse a stale digest or an oversized artifact."""
    expected = compute_plan_fingerprint(plan)
    if plan.plan_fingerprint != expected:
        raise SyncArtifactError("plan fingerprint does not match the semantic payload")
    payload = canonical_payload(plan)
    payload["plan_id"] = plan.plan_id
    payload["created_at"] = _format_timestamp(plan.created_at)
    payload["plan_fingerprint"] = plan.plan_fingerprint
    text = _canonical_json(payload)
    if len(text.encode("utf-8")) > MAX_ARTIFACT_BYTES:
        raise SyncArtifactError("plan artifact exceeds the 32 MiB limit")
    return text


def decode_plan(data: bytes | str) -> FrozenSyncPlan:
    """Decode and verify a canonical plan payload; no physical I/O."""
    raw = _parse(data)
    if type(raw) is not dict:
        _fail("plan must be an object")
    schema_version = _int(raw.get("schema_version"), "schema_version")
    algorithm_version = _int(raw.get("algorithm_version"), "algorithm_version")
    if (schema_version, algorithm_version) == (SCHEMA_VERSION, ALGORITHM_VERSION):
        top_keys = _TOP_KEYS_V1
    elif (schema_version, algorithm_version) == (SCHEMA_VERSION_V2, ALGORITHM_VERSION_V2):
        top_keys = _TOP_KEYS_V2
    else:
        _fail(f"unsupported plan schema/algorithm pair: {schema_version}/{algorithm_version}")
    payload = _obj(raw, "plan", top_keys)
    plan_id = _plan_id(payload["plan_id"])
    created_at = _timestamp(payload["created_at"], "created_at")
    try:
        topology = SyncTopology(payload["topology"])
    except (ValueError, TypeError) as exc:
        raise SyncArtifactError("invalid topology") from exc
    try:
        structure_mode = FileStructureMode(payload["structure_mode"])
    except (ValueError, TypeError) as exc:
        raise SyncArtifactError("invalid structure mode") from exc
    leader = payload["leader_device_id"]
    leader_id = None if leader is None else _device_id(leader, "leader_device_id")
    left_id = _device_id(payload["left_device_id"], "left_device_id")
    right_id = _device_id(payload["right_device_id"], "right_device_id")
    config_fingerprint = _digest(payload["config_fingerprint"], "config_fingerprint")
    left_fingerprint = _digest(payload["left_fingerprint"], "left_fingerprint")
    right_fingerprint = _digest(payload["right_fingerprint"], "right_fingerprint")
    scope = _decode_scope(payload["scope"])
    counts_payload = _obj(payload["counts"], "counts", frozenset({"metadata_match", "content_match"}))
    counts = SyncCounts(
        metadata_match=_int(counts_payload["metadata_match"], "counts.metadata_match"),
        content_match=_int(counts_payload["content_match"], "counts.content_match"),
    )
    observations_complete = _bool(payload["observations_complete"], "observations_complete")
    issues = tuple(
        _decode_issue(item, f"issues[{index}]") for index, item in enumerate(_list(payload["issues"], "issues"))
    )
    blockers = tuple(
        _decode_blocker(item, f"blockers[{index}]") for index, item in enumerate(_list(payload["blockers"], "blockers"))
    )
    actions = tuple(
        _decode_action(item, f"actions[{index}]") for index, item in enumerate(_list(payload["actions"], "actions"))
    )
    conflicts = tuple(
        _decode_conflict(item, f"conflicts[{index}]")
        for index, item in enumerate(_list(payload["conflicts"], "conflicts"))
    )
    previews = tuple(
        _decode_preview(item, f"delete_previews[{index}]")
        for index, item in enumerate(_list(payload["delete_previews"], "delete_previews"))
    )
    deletes = (
        tuple(
            _decode_delete(item, f"delete_actions[{index}]")
            for index, item in enumerate(_list(payload["delete_actions"], "delete_actions"))
        )
        if "delete_actions" in payload
        else ()
    )
    fingerprint = _digest(payload["plan_fingerprint"], "plan_fingerprint")
    try:
        plan = FrozenSyncPlan(
            topology=topology,
            actions=actions,
            conflicts=conflicts,
            plan_id=plan_id,
            created_at=created_at,
            left_device_id=left_id,
            right_device_id=right_id,
            leader_device_id=leader_id,
            structure_mode=structure_mode,
            scope=scope,
            config_fingerprint=config_fingerprint,
            left_fingerprint=left_fingerprint,
            right_fingerprint=right_fingerprint,
            plan_fingerprint=fingerprint,
            observations_complete=observations_complete,
            issues=issues,
            blockers=blockers,
            counts=counts,
            delete_previews=previews,
            delete_actions=deletes,
            algorithm_version=algorithm_version,
        )
    except Exception as exc:
        raise SyncArtifactError(f"plan is inconsistent: {exc}") from exc
    expected = hashlib.sha256(
        _canonical_json(
            _fingerprint_payload(
                {
                    key: value
                    for key, value in payload.items()
                    if key not in ("plan_id", "created_at", "plan_fingerprint")
                }
            )
        ).encode("utf-8")
    ).hexdigest()
    if expected != fingerprint:
        _fail("plan fingerprint does not match the semantic payload")
    return plan


def _decode_scope(value: Any) -> ResolvedSyncScope:
    payload = _obj(value, "scope", frozenset({"mode", "pair_id", "slot", "slots"}))
    mode = payload["mode"]
    if mode not in ("all", "slot", "pair"):
        _fail("scope.mode is invalid")
    pair_id = _optional_text(payload["pair_id"], "scope.pair_id")
    slot = _optional_text(payload["slot"], "scope.slot")
    slots: list[SyncSlotScope] = []
    for index, item in enumerate(_list(payload["slots"], "scope.slots")):
        name = f"scope.slots[{index}]"
        entry = _obj(
            item,
            name,
            frozenset({"slot", "left_roots", "right_roots", "left_target", "right_target"}),
        )
        slot_name = _text(entry["slot"], f"{name}.slot", max_length=128)
        left_roots = tuple(
            DeviceRoot(slot=slot_name, raw=_device_path(raw, f"{name}.left_roots"))
            for raw in _list(entry["left_roots"], f"{name}.left_roots")
        )
        right_roots = tuple(
            DeviceRoot(slot=slot_name, raw=_device_path(raw, f"{name}.right_roots"))
            for raw in _list(entry["right_roots"], f"{name}.right_roots")
        )
        left_target = (
            None
            if entry["left_target"] is None
            else DeviceRoot(slot=slot_name, raw=_device_path(entry["left_target"], f"{name}.left_target"))
        )
        right_target = (
            None
            if entry["right_target"] is None
            else DeviceRoot(slot=slot_name, raw=_device_path(entry["right_target"], f"{name}.right_target"))
        )
        slots.append(
            SyncSlotScope(
                slot=slot_name,
                left_roots=left_roots,
                right_roots=right_roots,
                left_target=left_target,
                right_target=right_target,
            )
        )
    try:
        return ResolvedSyncScope(mode=mode, slots=tuple(slots), pair_id=pair_id, slot=slot)
    except Exception as exc:
        raise SyncArtifactError(f"scope is inconsistent: {exc}") from exc


def _decode_issue(value: Any, name: str) -> SyncSideIssue:
    payload = _obj(value, name, frozenset({"device_id", "code", "path"}))
    return SyncSideIssue(
        device_id=_device_id(payload["device_id"], f"{name}.device_id"),
        code=_text(payload["code"], f"{name}.code", max_length=128),
        path=_optional_text(payload["path"], f"{name}.path"),
    )


def _decode_blocker(value: Any, name: str) -> SyncBlocker:
    payload = _obj(value, name, frozenset({"code", "slot"}))
    code = payload["code"]
    if code not in ("invalid_coverage", "artifact_limit"):
        _fail(f"{name}.code is invalid")
    return SyncBlocker(code=code, slot=_optional_text(payload["slot"], f"{name}.slot"))


def _decode_action(value: Any, name: str) -> SyncAction:
    payload = _obj(
        value,
        name,
        frozenset({"kind", "path", "source", "target", "expected_size", "expected_modified_at", "expected_sha256"}),
    )
    if payload["kind"] != SyncActionKind.COPY.value:
        _fail(f"{name}.kind must be copy")
    size = _int(payload["expected_size"], f"{name}.expected_size")
    modified = _timestamp(payload["expected_modified_at"], f"{name}.expected_modified_at")
    digest = payload["expected_sha256"]
    if digest is not None:
        digest = _digest(digest, f"{name}.expected_sha256")
    return SyncAction(
        kind=SyncActionKind.COPY,
        path=_canonical_path(payload["path"], f"{name}.path"),
        source=_location(payload["source"], f"{name}.source"),
        target=_location(payload["target"], f"{name}.target"),
        expected_size=size,
        expected_modified_at=modified,
        expected_sha256=digest,
    )


def _decode_conflict(value: Any, name: str) -> SyncConflict:
    payload = _obj(
        value,
        name,
        frozenset(
            {
                "path",
                "left",
                "right",
                "left_evidence",
                "right_evidence",
                "reason",
                "resolution",
                "preferred_device_id",
            }
        ),
    )
    left = _device_id(payload["left"], f"{name}.left")
    right = _device_id(payload["right"], f"{name}.right")
    preferred = payload["preferred_device_id"]
    preferred_id = None if preferred is None else _device_id(preferred, f"{name}.preferred_device_id")
    reason = _text(payload["reason"], f"{name}.reason", max_length=128)
    if reason not in _REASONS:
        _fail(f"{name}.reason is invalid")
    resolution = _text(payload["resolution"], f"{name}.resolution", max_length=128)
    if resolution not in _RESOLUTIONS:
        _fail(f"{name}.resolution is invalid")
    left_evidence = tuple(
        _evidence(item, f"{name}.left_evidence[{index}]")
        for index, item in enumerate(_list(payload["left_evidence"], f"{name}.left_evidence"))
    )
    right_evidence = tuple(
        _evidence(item, f"{name}.right_evidence[{index}]")
        for index, item in enumerate(_list(payload["right_evidence"], f"{name}.right_evidence"))
    )
    left_first = left_evidence[0] if left_evidence else None
    right_first = right_evidence[0] if right_evidence else None
    return SyncConflict(
        path=_canonical_path(payload["path"], f"{name}.path"),
        left=left,
        right=right,
        left_location=None if left_first is None else left_first.location,
        right_location=None if right_first is None else right_first.location,
        left_size=None if left_first is None else left_first.size,
        right_size=None if right_first is None else right_first.size,
        left_modified_at=None if left_first is None else left_first.modified_at,
        right_modified_at=None if right_first is None else right_first.modified_at,
        reason=reason,
        resolution=resolution,
        left_evidence=left_evidence,
        right_evidence=right_evidence,
        preferred_device_id=preferred_id,
    )


def _decode_preview(value: Any, name: str) -> SyncDeletePreview:
    payload = _obj(value, name, frozenset({"path", "target", "leader_device_id", "proof"}))
    proof = payload["proof"]
    if proof not in ("exact_locations", "recursive_names"):
        _fail(f"{name}.proof is invalid")
    return SyncDeletePreview(
        path=_canonical_path(payload["path"], f"{name}.path"),
        target=_evidence(payload["target"], f"{name}.target"),
        leader_device_id=_device_id(payload["leader_device_id"], f"{name}.leader_device_id"),
        proof=proof,
    )


def _decode_delete(value: Any, name: str) -> SyncFileDelete:
    payload = _obj(value, name, frozenset({"path", "target", "leader_device_id", "proof"}))
    proof = payload["proof"]
    if proof not in ("exact_locations", "recursive_names"):
        _fail(f"{name}.proof is invalid")
    return SyncFileDelete(
        path=_canonical_path(payload["path"], f"{name}.path"),
        target=_evidence(payload["target"], f"{name}.target"),
        leader_device_id=_device_id(payload["leader_device_id"], f"{name}.leader_device_id"),
        proof=proof,
    )


def _kind_for_raw(raw: str) -> DeviceKind:
    return DeviceKind.WINDOWS if PureWindowsPath(raw).is_absolute() or "\\\\" in raw else DeviceKind.ANDROID


def unpromoted_delete_previews(plan: FrozenSyncPlan) -> tuple[Any, ...]:
    """Previews that were not promoted into executable DELETE actions."""
    promoted = {
        (
            delete.path.slot,
            str(delete.path.path.value),
            delete.target.location.device_id.value,
            path_key(_kind_for_raw(delete.target.location.raw_path), delete.target.location.raw_path),
        )
        for delete in plan.delete_actions
    }
    return tuple(
        preview
        for preview in plan.delete_previews
        if (
            preview.path.slot,
            str(preview.path.path.value),
            preview.target.location.device_id.value,
            path_key(_kind_for_raw(preview.target.location.raw_path), preview.target.location.raw_path),
        )
        not in promoted
    )


__all__ = [
    "ALGORITHM_VERSION",
    "ALGORITHM_VERSION_V2",
    "MAX_ARTIFACT_BYTES",
    "SCHEMA_VERSION",
    "SCHEMA_VERSION_V2",
    "canonical_payload",
    "compute_plan_fingerprint",
    "decode_plan",
    "encode_plan",
    "unpromoted_delete_previews",
]
