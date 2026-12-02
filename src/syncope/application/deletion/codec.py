"""Strict canonical JSON codec for deletion artifacts.

Schema v1 is a closed document: every top-level key is mandatory, unknown keys
are refused, mutable execution state is never serialized, and decoding rejects
any payload that is not the exact canonical re-encoding of the artifact.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, cast

from syncope.application.deletion.models import (
    DELETION_WARNINGS,
    DeletionArtifact,
    DeletionTarget,
    PlaylistGuard,
)
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.tracks.models import TrackId

SCHEMA_VERSION = 1
MAX_ARTIFACT_BYTES = 32 * 1024 * 1024
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
_MAX_TEXT = 4096
_TOP_KEYS = frozenset(
    {
        "schema_version",
        "plan_id",
        "mode",
        "selected_id",
        "device_fingerprint",
        "matching_fingerprint",
        "deletion_fingerprint",
        "matches",
        "owners",
        "unlinks",
        "playlists",
        "warnings",
    }
)


class DeletionArtifactError(Exception):
    """A deletion payload is malformed, non-canonical or tampered with."""


def _fail(message: str) -> None:
    raise DeletionArtifactError(message)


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
            _fail("deletion artifact exceeds the 32 MiB limit")
        try:
            text = data.decode("utf-8", "strict")
        except UnicodeDecodeError as exc:
            raise DeletionArtifactError("deletion payload is not valid UTF-8") from exc
    elif isinstance(data, str):
        if len(data.encode("utf-8")) > MAX_ARTIFACT_BYTES:
            _fail("deletion artifact exceeds the 32 MiB limit")
        text = data
    try:
        return json.loads(
            text,
            object_pairs_hook=_no_duplicates,
            parse_constant=_reject_constant,
        )
    except DeletionArtifactError:
        raise
    except (ValueError, RecursionError) as exc:
        raise DeletionArtifactError(f"deletion payload is not valid JSON: {exc}") from exc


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
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except ValueError as exc:
        raise DeletionArtifactError(f"{name} is not a valid timestamp") from exc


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
    payload = _obj(value, name, frozenset({"device_id", "raw_path"}))
    try:
        return DeviceLocation(
            DeviceId(_text(payload["device_id"], f"{name}.device_id", max_length=128)),
            _device_path(payload["raw_path"], f"{name}.raw_path"),
        )
    except Exception as exc:
        if isinstance(exc, DeletionArtifactError):
            raise
        raise DeletionArtifactError(f"{name} is not a valid device location") from exc


def _precondition(value: Any, name: str) -> FilePrecondition | None:
    if value is None:
        return None
    payload = _obj(value, name, frozenset({"size", "modified_at"}))
    try:
        return FilePrecondition(
            size=_int(payload["size"], f"{name}.size"),
            modified_at=_timestamp(payload["modified_at"], f"{name}.modified_at"),
        )
    except DeletionArtifactError:
        raise
    except Exception as exc:
        raise DeletionArtifactError(f"{name} is not a valid file precondition") from exc


def _target(value: Any, name: str) -> DeletionTarget:
    payload = _obj(value, name, frozenset({"location", "expected", "sha256"}))
    digest = payload["sha256"]
    if digest is not None:
        digest = _digest(digest, f"{name}.sha256")
    try:
        return DeletionTarget(
            location=_location(payload["location"], f"{name}.location"),
            expected=_precondition(payload["expected"], f"{name}.expected"),
            sha256=digest,
        )
    except DeletionArtifactError:
        raise
    except Exception as exc:
        raise DeletionArtifactError(f"{name} is not a valid deletion target") from exc


def _guard(value: Any, name: str) -> PlaylistGuard:
    payload = _obj(value, name, frozenset({"original", "output", "removed_lines"}))
    output_value = payload["output"]
    output: bytes | None
    if output_value is None:
        output = None
    elif type(output_value) is str:
        try:
            output = base64.b64decode(output_value, validate=True)
        except Exception as exc:
            raise DeletionArtifactError(f"{name}.output is not valid base64") from exc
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
    except DeletionArtifactError:
        raise
    except Exception as exc:
        raise DeletionArtifactError(f"{name} is not a valid playlist guard") from exc


def _list(value: Any, name: str) -> list[Any]:
    if type(value) is not list:
        _fail(f"{name} must be an array")
    return cast(list[Any], value)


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


def canonical_payload(artifact: DeletionArtifact) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "plan_id": artifact.plan_id,
        "mode": artifact.mode,
        "selected_id": artifact.selected_id,
        "device_fingerprint": artifact.device_fingerprint,
        "matching_fingerprint": artifact.matching_fingerprint,
        "deletion_fingerprint": artifact.deletion_fingerprint,
        "matches": [[first, second] for first, second in artifact.matches],
        "owners": [
            [track_id.value, [_location_payload(location) for location in locations]]
            for track_id, locations in artifact.owners
        ],
        "unlinks": [_target_payload(target) for target in artifact.unlinks],
        "playlists": [_guard_payload(guard) for guard in artifact.playlists],
        "warnings": list(artifact.warnings),
    }


def _canonical_json(payload: Any) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def encode_deletion(artifact: DeletionArtifact) -> str:
    """Encode one artifact into its exact canonical UTF-8 JSON text."""
    if not isinstance(artifact, DeletionArtifact):
        raise DeletionArtifactError("only a DeletionArtifact can be encoded")
    text = _canonical_json(canonical_payload(artifact))
    if len(text.encode("utf-8")) > MAX_ARTIFACT_BYTES:
        raise DeletionArtifactError("deletion artifact exceeds the 32 MiB limit")
    return text


def decode_deletion(data: bytes | str) -> DeletionArtifact:
    """Decode and verify a canonical artifact; no physical I/O."""
    raw = _parse(data)
    payload = _obj(raw, "artifact", _TOP_KEYS)
    if _int(payload["schema_version"], "schema_version") != SCHEMA_VERSION:
        _fail(f"unsupported deletion schema version: {payload['schema_version']!r}")
    mode = payload["mode"]
    if mode not in ("omni_track", "track_device", "playlist_device"):
        _fail("invalid deletion mode")
    matching = payload["matching_fingerprint"]
    matching_fingerprint = None if matching is None else _digest(matching, "matching_fingerprint")
    matches = tuple(
        _match(item, f"matches[{index}]") for index, item in enumerate(_list(payload["matches"], "matches"))
    )
    owners = tuple(_owner(item, f"owners[{index}]") for index, item in enumerate(_list(payload["owners"], "owners")))
    unlinks = tuple(
        _target(item, f"unlinks[{index}]") for index, item in enumerate(_list(payload["unlinks"], "unlinks"))
    )
    playlists = tuple(
        _guard(item, f"playlists[{index}]") for index, item in enumerate(_list(payload["playlists"], "playlists"))
    )
    warnings = tuple(
        _text(item, f"warnings[{index}]") for index, item in enumerate(_list(payload["warnings"], "warnings"))
    )
    if not set(warnings) <= DELETION_WARNINGS:
        _fail("warnings must belong to the closed deletion warning set")
    try:
        artifact = DeletionArtifact(
            plan_id=_plan_id(payload["plan_id"]),
            mode=mode,
            selected_id=_text(payload["selected_id"], "selected_id"),
            device_fingerprint=_digest(payload["device_fingerprint"], "device_fingerprint"),
            matching_fingerprint=matching_fingerprint,
            deletion_fingerprint=_digest(payload["deletion_fingerprint"], "deletion_fingerprint"),
            matches=matches,
            owners=owners,
            unlinks=unlinks,
            playlists=playlists,
            warnings=warnings,
        )
    except DeletionArtifactError:
        raise
    except Exception as exc:
        raise DeletionArtifactError(f"deletion artifact is inconsistent: {exc}") from exc
    if encode_deletion(artifact) != (data if isinstance(data, str) else data.decode("utf-8")):
        _fail("deletion artifact is not the exact canonical encoding")
    return artifact


def _match(value: Any, name: str) -> tuple[str, str]:
    items = _list(value, name)
    if len(items) != 2:
        _fail(f"{name} must be a pair")
    return (_text(items[0], f"{name}[0]"), _text(items[1], f"{name}[1]"))


def _owner(value: Any, name: str) -> tuple[TrackId, tuple[DeviceLocation, ...]]:
    items = _list(value, name)
    if len(items) != 2:
        _fail(f"{name} must be [track_id, locations]")
    try:
        track_id = TrackId(_text(items[0], f"{name}[0]"))
    except DeletionArtifactError:
        raise
    except Exception as exc:
        raise DeletionArtifactError(f"{name}[0] is not a valid track id") from exc
    locations = tuple(
        _location(item, f"{name}[1][{index}]") for index, item in enumerate(_list(items[1], f"{name}[1]"))
    )
    return track_id, locations


def compute_deletion_digest(artifact: DeletionArtifact) -> str:
    """SHA-256 of the canonical artifact bytes; used by the SQL journal."""
    return hashlib.sha256(encode_deletion(artifact).encode("utf-8")).hexdigest()


__all__ = [
    "MAX_ARTIFACT_BYTES",
    "SCHEMA_VERSION",
    "DeletionArtifactError",
    "canonical_payload",
    "compute_deletion_digest",
    "decode_deletion",
    "encode_deletion",
]
