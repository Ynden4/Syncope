"""Strict canonical JSON codec for sealed full-sync artifacts (ADR-0033)."""

from __future__ import annotations

import base64
import json
import re
from datetime import UTC, datetime
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, cast

from syncope.application.codec_support import dumps_json
from syncope.application.deletion.models import DeletionTarget, PlaylistGuard
from syncope.application.full_sync.errors import FullSyncPlanError
from syncope.application.full_sync.models import (
    WARNING_SEVERITIES,
    FullSyncDeletionPlan,
    FullSyncUnlink,
    FullSyncWarning,
    PlaylistDeletion,
    PreservedReason,
    PreservedTrack,
    WarningSeverity,
)
from syncope.application.settings.enums import ScopePolicy
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.sync.models import SyncTopology
from syncope.domain.tracks.models import TrackId

FULL_SYNC_SCHEMA_VERSION = 1
MAX_ARTIFACT_BYTES = 96 * 1024 * 1024
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
_MAX_TEXT = 4096

_DELETION_TOP_KEYS_V1 = frozenset(
    {
        "schema_version",
        "topology",
        "scope_policy",
        "unlinks",
        "playlist_purges",
        "catalog_delete_track_ids",
        "merged_track_ids",
        "preserved_tracks",
        "warnings",
        "config_fingerprint",
    }
)
_DELETION_TOP_KEYS_V2 = _DELETION_TOP_KEYS_V1 | {"playlist_deletes"}
_UNLINK_KEYS = frozenset({"track_id", "target"})
_PLAYLIST_DELETE_KEYS = frozenset({"pair_id", "manual", "target", "expected_pair_digest", "cleanup_only"})
_TARGET_KEYS = frozenset({"location", "expected", "sha256"})
_LOCATION_KEYS = frozenset({"device_id", "raw_path"})
_PRECONDITION_KEYS = frozenset({"size", "modified_at"})
_GUARD_KEYS = frozenset({"original", "output", "removed_lines"})
_PRESERVED_KEYS = frozenset({"track_id", "reason"})
_WARNING_KEYS = frozenset({"code", "severity", "message", "track_id", "device_id", "path"})


def _fail(message: str) -> None:
    raise FullSyncPlanError(message)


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
            _fail("full-sync artifact exceeds the size limit")
        try:
            text = data.decode("utf-8", "strict")
        except UnicodeDecodeError as exc:
            raise FullSyncPlanError("full-sync payload is not valid UTF-8") from exc
    else:
        if len(data.encode("utf-8")) > MAX_ARTIFACT_BYTES:
            _fail("full-sync artifact exceeds the size limit")
        text = data
    try:
        return json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_reject_constant)
    except FullSyncPlanError:
        raise
    except (ValueError, RecursionError) as exc:
        raise FullSyncPlanError(f"full-sync payload is not valid JSON: {exc}") from exc


def _obj(value: Any, name: str, keys: frozenset[str]) -> dict[str, Any]:
    if type(value) is not dict:
        _fail(f"{name} must be an object")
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


def _digest(value: Any, name: str, *, required: bool = True) -> str | None:
    if value is None and not required:
        return None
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
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except ValueError as exc:
        raise FullSyncPlanError(f"{name} is not a valid timestamp") from exc


def _format_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _device_path(value: Any, name: str) -> str:
    text = _text(value, name)
    windows = PureWindowsPath(text)
    posix = PurePosixPath(text)
    if not (windows.is_absolute() or posix.is_absolute()) or ".." in windows.parts or ".." in posix.parts:
        _fail(f"{name} must be an absolute device path without traversal")
    return text


def _location(value: Any, name: str) -> DeviceLocation:
    payload = _obj(value, name, _LOCATION_KEYS)
    try:
        return DeviceLocation(
            DeviceId(_text(payload["device_id"], f"{name}.device_id", max_length=128)),
            _device_path(payload["raw_path"], f"{name}.raw_path"),
        )
    except FullSyncPlanError:
        raise
    except Exception as exc:
        raise FullSyncPlanError(f"{name} is not a valid device location") from exc


def _precondition(value: Any, name: str) -> FilePrecondition | None:
    if value is None:
        return None
    payload = _obj(value, name, _PRECONDITION_KEYS)
    try:
        return FilePrecondition(
            size=_int(payload["size"], f"{name}.size"),
            modified_at=_timestamp(payload["modified_at"], f"{name}.modified_at"),
        )
    except FullSyncPlanError:
        raise
    except Exception as exc:
        raise FullSyncPlanError(f"{name} is not a valid file precondition") from exc


def _target(value: Any, name: str) -> DeletionTarget:
    payload = _obj(value, name, _TARGET_KEYS)
    try:
        return DeletionTarget(
            location=_location(payload["location"], f"{name}.location"),
            expected=_precondition(payload["expected"], f"{name}.expected"),
            sha256=_digest(payload["sha256"], f"{name}.sha256", required=False),
        )
    except FullSyncPlanError:
        raise
    except Exception as exc:
        raise FullSyncPlanError(f"{name} is not a valid deletion target") from exc


def _guard(value: Any, name: str) -> PlaylistGuard:
    payload = _obj(value, name, _GUARD_KEYS)
    output_value = payload["output"]
    output: bytes | None
    if output_value is None:
        output = None
    elif type(output_value) is str:
        try:
            output = base64.b64decode(output_value, validate=True)
        except Exception as exc:
            raise FullSyncPlanError(f"{name}.output is not valid base64") from exc
        if base64.b64encode(output).decode("ascii") != output_value:
            _fail(f"{name}.output is not canonical padded base64")
    else:
        _fail(f"{name}.output must be base64 or null")
    removed = tuple(
        _int(item, f"{name}.removed_lines") for item in _list(payload["removed_lines"], f"{name}.removed_lines")
    )
    try:
        return PlaylistGuard(
            original=_target(payload["original"], f"{name}.original"),
            output=output,
            removed_lines=removed,
        )
    except FullSyncPlanError:
        raise
    except Exception as exc:
        raise FullSyncPlanError(f"{name} is not a valid playlist guard") from exc


def _list(value: Any, name: str) -> list[Any]:
    if type(value) is not list:
        _fail(f"{name} must be an array")
    return cast(list[Any], value)


def _track_id(value: Any, name: str) -> TrackId:
    try:
        return TrackId(_text(value, name))
    except FullSyncPlanError:
        raise
    except Exception as exc:
        raise FullSyncPlanError(f"{name} is not a valid track id") from exc


def _location_payload(location: DeviceLocation) -> dict[str, str]:
    return {"device_id": location.device_id.value, "raw_path": location.raw_path}


def _precondition_payload(value: FilePrecondition | None) -> dict[str, Any] | None:
    if value is None:
        return None
    return {"size": value.size, "modified_at": _format_timestamp(value.modified_at)}


def _target_payload(target: DeletionTarget) -> dict[str, Any]:
    return {
        "location": _location_payload(target.location),
        "expected": _precondition_payload(target.expected),
        "sha256": target.sha256,
    }


def _guard_payload(guard: PlaylistGuard) -> dict[str, Any]:
    return {
        "original": _target_payload(guard.original),
        "output": None if guard.output is None else base64.b64encode(guard.output).decode("ascii"),
        "removed_lines": list(guard.removed_lines),
    }


def _playlist_deletion_payload(deletion: PlaylistDeletion) -> dict[str, Any]:
    return {
        "pair_id": deletion.pair_id,
        "manual": deletion.manual,
        "target": _target_payload(deletion.target),
        "expected_pair_digest": deletion.expected_pair_digest,
        "cleanup_only": deletion.cleanup_only,
    }


def deletion_payload(plan: FullSyncDeletionPlan) -> dict[str, Any]:
    """Canonical object of one deletion plan."""
    payload: dict[str, Any] = {
        "schema_version": plan.schema_version,
        "topology": plan.topology.value,
        "scope_policy": plan.scope_policy.value,
        "unlinks": [
            {"track_id": unlink.track_id.value, "target": _target_payload(unlink.target)} for unlink in plan.unlinks
        ],
        "playlist_purges": [_guard_payload(guard) for guard in plan.playlist_purges],
        "catalog_delete_track_ids": [track_id.value for track_id in plan.catalog_delete_track_ids],
        "merged_track_ids": [track_id.value for track_id in plan.merged_track_ids],
        "preserved_tracks": [
            {"track_id": track.track_id.value, "reason": track.reason.value} for track in plan.preserved_tracks
        ],
        "warnings": [
            {
                "code": warning.code,
                "severity": warning.severity.value,
                "message": warning.message,
                "track_id": None if warning.track_id is None else warning.track_id.value,
                "device_id": None if warning.device_id is None else warning.device_id.value,
                "path": warning.path,
            }
            for warning in plan.warnings
        ],
        "config_fingerprint": plan.config_fingerprint,
    }
    if plan.schema_version >= 2:
        payload["playlist_deletes"] = [_playlist_deletion_payload(deletion) for deletion in plan.playlist_deletes]
    return payload


def _deletion_from_payload(value: Any) -> FullSyncDeletionPlan:
    if type(value) is not dict:
        _fail("deletion_plan must be a JSON object")
    version = value.get("schema_version")
    if version == 1:
        keys = _DELETION_TOP_KEYS_V1
    elif version == 2:
        keys = _DELETION_TOP_KEYS_V2
    else:
        _fail("unsupported deletion plan schema version")
    payload = _obj(value, "deletion_plan", keys)
    if _int(payload["schema_version"], "deletion_plan.schema_version") != version:
        _fail("unsupported deletion plan schema version")
    try:
        topology = SyncTopology(payload["topology"])
        scope_policy = ScopePolicy(payload["scope_policy"])
    except (TypeError, ValueError) as exc:
        raise FullSyncPlanError("deletion plan has an invalid topology or scope policy") from exc
    unlinks = tuple(
        _unlink(item, f"deletion_plan.unlinks[{index}]")
        for index, item in enumerate(_list(payload["unlinks"], "deletion_plan.unlinks"))
    )
    purges = tuple(
        _guard(item, f"deletion_plan.playlist_purges[{index}]")
        for index, item in enumerate(_list(payload["playlist_purges"], "deletion_plan.playlist_purges"))
    )
    playlist_deletes: tuple[PlaylistDeletion, ...] = ()
    if version >= 2:
        playlist_deletes = tuple(
            _playlist_deletion(item, f"deletion_plan.playlist_deletes[{index}]")
            for index, item in enumerate(_list(payload["playlist_deletes"], "deletion_plan.playlist_deletes"))
        )
    delete_ids = tuple(
        _track_id(item, f"deletion_plan.catalog_delete_track_ids[{index}]")
        for index, item in enumerate(
            _list(payload["catalog_delete_track_ids"], "deletion_plan.catalog_delete_track_ids")
        )
    )
    merged_ids = tuple(
        _track_id(item, f"deletion_plan.merged_track_ids[{index}]")
        for index, item in enumerate(_list(payload["merged_track_ids"], "deletion_plan.merged_track_ids"))
    )
    preserved = tuple(
        _preserved(item, f"deletion_plan.preserved_tracks[{index}]")
        for index, item in enumerate(_list(payload["preserved_tracks"], "deletion_plan.preserved_tracks"))
    )
    warnings = tuple(
        _warning(item, f"deletion_plan.warnings[{index}]")
        for index, item in enumerate(_list(payload["warnings"], "deletion_plan.warnings"))
    )
    try:
        return FullSyncDeletionPlan(
            topology=topology,
            scope_policy=scope_policy,
            unlinks=unlinks,
            playlist_purges=purges,
            catalog_delete_track_ids=delete_ids,
            preserved_tracks=preserved,
            warnings=warnings,
            merged_track_ids=merged_ids,
            playlist_deletes=playlist_deletes,
            schema_version=version,
            config_fingerprint=cast(str, _digest(payload["config_fingerprint"], "deletion_plan.config_fingerprint")),
        )
    except FullSyncPlanError:
        raise
    except Exception as exc:
        raise FullSyncPlanError(f"deletion plan is inconsistent: {exc}") from exc


def _unlink(value: Any, name: str) -> FullSyncUnlink:
    payload = _obj(value, name, _UNLINK_KEYS)
    try:
        return FullSyncUnlink(
            track_id=_track_id(payload["track_id"], f"{name}.track_id"),
            target=_target(payload["target"], f"{name}.target"),
        )
    except FullSyncPlanError:
        raise
    except Exception as exc:
        raise FullSyncPlanError(f"{name} is not a valid unlink") from exc


def _playlist_deletion(value: Any, name: str) -> PlaylistDeletion:
    payload = _obj(value, name, _PLAYLIST_DELETE_KEYS)
    manual = payload["manual"]
    cleanup_only = payload["cleanup_only"]
    if type(manual) is not bool:
        _fail(f"{name}.manual must be a boolean")
    if type(cleanup_only) is not bool:
        _fail(f"{name}.cleanup_only must be a boolean")
    try:
        return PlaylistDeletion(
            pair_id=_text(payload["pair_id"], f"{name}.pair_id", max_length=128),
            manual=manual,
            target=_target(payload["target"], f"{name}.target"),
            expected_pair_digest=cast(str, _digest(payload["expected_pair_digest"], f"{name}.expected_pair_digest")),
            cleanup_only=cleanup_only,
        )
    except FullSyncPlanError:
        raise
    except Exception as exc:
        raise FullSyncPlanError(f"{name} is not a valid playlist deletion") from exc


def _preserved(value: Any, name: str) -> PreservedTrack:
    payload = _obj(value, name, _PRESERVED_KEYS)
    try:
        return PreservedTrack(
            track_id=_track_id(payload["track_id"], f"{name}.track_id"),
            reason=PreservedReason(payload["reason"]),
        )
    except FullSyncPlanError:
        raise
    except Exception as exc:
        raise FullSyncPlanError(f"{name} is not a valid preserved track") from exc


def _warning(value: Any, name: str) -> FullSyncWarning:
    payload = _obj(value, name, _WARNING_KEYS)
    code = _text(payload["code"], f"{name}.code", max_length=128)
    if code not in WARNING_SEVERITIES:
        _fail(f"{name}.code is not a known warning")
    try:
        severity = WarningSeverity(payload["severity"])
    except (TypeError, ValueError) as exc:
        raise FullSyncPlanError(f"{name}.severity is invalid") from exc
    if WARNING_SEVERITIES[code] is not severity:
        _fail(f"{name}.severity does not match its code")
    track = payload["track_id"]
    device = payload["device_id"]
    try:
        return FullSyncWarning(
            code=code,
            severity=severity,
            message=_text(payload["message"], f"{name}.message"),
            track_id=None if track is None else _track_id(track, f"{name}.track_id"),
            device_id=None if device is None else DeviceId(_text(device, f"{name}.device_id", max_length=128)),
            path=_optional_text(payload["path"], f"{name}.path"),
        )
    except FullSyncPlanError:
        raise
    except Exception as exc:
        raise FullSyncPlanError(f"{name} is not a valid warning") from exc


def _canonical_json(payload: Any) -> str:
    return dumps_json(
        payload,
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def encode_deletion_plan(plan: FullSyncDeletionPlan) -> str:
    """Encode one deletion plan as exact canonical JSON."""
    if type(plan) is not FullSyncDeletionPlan:
        raise FullSyncPlanError("only a FullSyncDeletionPlan can be encoded")
    return _canonical_json(deletion_payload(plan))


def decode_deletion_plan(data: bytes | str) -> FullSyncDeletionPlan:
    """Decode and verify a canonical deletion plan; no physical I/O."""
    payload = _parse(data)
    plan = _deletion_from_payload(payload)
    if encode_deletion_plan(plan) != (data if isinstance(data, str) else data.decode("utf-8")):
        _fail("deletion plan is not the exact canonical encoding")
    return plan


__all__ = [
    "FULL_SYNC_SCHEMA_VERSION",
    "MAX_ARTIFACT_BYTES",
    "decode_deletion_plan",
    "deletion_payload",
    "encode_deletion_plan",
]
