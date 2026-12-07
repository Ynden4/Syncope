"""Canonical JSON codec for frozen playlist sync plans.

The artifact is compact UTF-8 JSON with sorted keys and deterministically sorted
arrays. Decoding is strict: unknown or missing fields, duplicate JSON keys,
noncanonical ordering, malformed digests/timestamps and an embedded plan-id
mismatch are all rejected before any write can use the plan.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, NoReturn, cast

from syncope.application.codec_support import dumps_json
from syncope.application.playlists.sync.discovery import (
    PlaylistCandidate,
    PlaylistPairProposal,
    discovery_pair_id,
)
from syncope.application.playlists.sync.errors import (
    DiscoveryReportInvalidError,
    InvalidPlaylistSyncPlanError,
    PlaylistPlanInvalidError,
    PlaylistPlanLimitError,
)
from syncope.application.playlists.sync.models import (
    ISSUE_CODES,
    AudioGuard,
    CreatedPairLink,
    DuplicateEvidence,
    DuplicateMode,
    DuplicateOccurrence,
    FrozenPairPlan,
    FrozenPlaylistPlan,
    Issue,
    MissingPlaylistTarget,
    PairMode,
    PlaylistWrite,
    PlaylistWriteKind,
)
from syncope.application.settings.enums import PlaylistMatchKind, PlaylistPairSource
from syncope.application.settings.pairs import PlaylistPair, PlaylistRef, playlist_pair_payload
from syncope.domain.devices.models import DeviceId, DeviceRoot, RootRole
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.playlists.models import PlaylistId
from syncope.domain.sync.models import FileEvidence
from syncope.domain.tracks.models import TrackId

if TYPE_CHECKING:
    from syncope.application.playlists.sync.discovery import DiscoveryReport

MAX_PLAN_ARTIFACT_BYTES = 32 * 1024 * 1024
MAX_DISCOVERY_REPORT_BYTES = 8 * 1024 * 1024
_DIGEST = re.compile(r"[0-9a-f]{64}")
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
_PLAN_ID = re.compile(r"[0-9a-f]{32}")
_AUTO_PAIR_ID = re.compile(r"auto-[0-9a-f]{64}")

_PLAN_KEYS = {
    "schema_version",
    "algorithm_version",
    "plan_id",
    "created_at",
    "left_device_id",
    "right_device_id",
    "requested_pair_id",
    "config_fingerprint",
    "pairs",
    "writes",
}
_PAIR_KEYS = {
    "pair_id",
    "mode",
    "leader_device_id",
    "left",
    "right",
    "left_duplicates",
    "right_duplicates",
    "audio_guards",
    "issues",
    "duplicates",
}
_FACT_KEYS = {"location", "size", "modified_at", "sha256"}
_LOCATION_KEYS = {"device_id", "path"}
_ISSUE_KEYS = {"code", "device_id", "line", "blocking"}
_DUPLICATE_KEYS = {"device_id", "kept_position", "duplicate_position", "evidence", "removed"}
_GUARD_KEYS = {"fact", "track_id"}
_GUARD_KEYS_V3 = _GUARD_KEYS | {"projected"}
_WRITE_KEYS_V1 = {
    "pair_id",
    "target",
    "output_utf8",
    "output_sha256",
    "entries_before",
    "entries_after",
    "merge_removed",
    "duplicates_removed",
}
_WRITE_KEYS_V2 = _WRITE_KEYS_V1 | {"kind", "link"}
_TARGET_KINDS = {"file", "missing"}
_MISSING_KEYS = {"kind", "location", "root"}
_ROOT_KEYS = {"raw", "slot", "roles"}
_LINK_KEYS = {"expected", "desired"}
_PAIR_CONFIG_KEYS = {"id", "name", "source", "confidence", "matched_by", "master", "enabled", "refs"}
_PAIR_REF_KEYS = {"playlist_id", "path", "name", "duplicates"}
_V2_ISSUE_CODES = frozenset(
    {
        "playlist_create_wrong_direction",
        "playlist_create_no_target",
        "playlist_create_ambiguous",
        "playlist_create_incomplete",
        "create_unavailable",
        "create_uncertain",
        "playlist_link_unsaved",
    }
)
_V1_ISSUE_CODES = ISSUE_CODES - _V2_ISSUE_CODES
_REPORT_KEYS = {"complete", "proposals", "saved_count"}
_REPORT_PROPOSAL_KEYS = {"left", "right", "pair_id", "score_bps", "matched_by", "status"}
_REPORT_CANDIDATE_KEYS = {
    "complete",
    "device_id",
    "identities",
    "name",
    "path",
    "playlist_id",
    "reserved",
    "verified",
}


def _fail(message: str) -> NoReturn:
    raise PlaylistPlanInvalidError(message)


def _object(value: object, keys: set[str], context: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(f"{context} must be a JSON object")
    actual = set(cast(dict[str, Any], value))
    if actual != keys:
        missing = sorted(keys - actual)
        extra = sorted(actual - keys)
        _fail(f"{context} has wrong fields (missing={missing}, extra={extra})")
    return cast(dict[str, Any], value)


def _string(value: object, context: str) -> str:
    if not isinstance(value, str):
        _fail(f"{context} must be a string")
    return value


def _optional_string(value: object, context: str) -> str | None:
    return None if value is None else _string(value, context)


def _optional_number(value: object, context: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(f"{context} must be a number or null")
    return float(value)


def _integer(value: object, context: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        _fail(f"{context} must be an integer >= {minimum}")
    return value


def _boolean(value: object, context: str) -> bool:
    if type(value) is not bool:
        _fail(f"{context} must be a boolean")
    return value


def _digest(value: object, context: str, *, nullable: bool = False) -> str | None:
    if value is None and nullable:
        return None
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        _fail(f"{context} must be a lowercase SHA-256 digest")
    return value


def _timestamp(value: object, context: str) -> datetime:
    if not isinstance(value, str) or _TIMESTAMP.fullmatch(value) is None:
        _fail(f"{context} must be a UTC timestamp with six fractional digits")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError as exc:
        _fail(f"{context} is not a valid UTC timestamp: {exc}")
    return parsed.replace(tzinfo=UTC)


def _format_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _location(value: object, context: str) -> DeviceLocation:
    payload = _object(value, _LOCATION_KEYS, context)
    try:
        return DeviceLocation(
            device_id=DeviceId(_string(payload["device_id"], f"{context}.device_id")),
            raw_path=_string(payload["path"], f"{context}.path"),
        )
    except InvalidPlaylistSyncPlanError:
        raise
    except Exception as exc:
        raise PlaylistPlanInvalidError(f"{context} is not a valid device location: {exc}") from exc


def _fact(value: object, context: str, *, digest_required: bool = False) -> FileEvidence:
    payload = _object(value, _FACT_KEYS, context)
    digest = _digest(payload["sha256"], f"{context}.sha256", nullable=not digest_required)
    if digest_required and digest is None:
        _fail(f"{context}.sha256 is required")
    try:
        return FileEvidence(
            location=_location(payload["location"], f"{context}.location"),
            size=_integer(payload["size"], f"{context}.size"),
            modified_at=_timestamp(payload["modified_at"], f"{context}.modified_at"),
            sha256=digest,
        )
    except InvalidPlaylistSyncPlanError:
        raise
    except Exception as exc:
        raise PlaylistPlanInvalidError(f"{context} is not valid file evidence: {exc}") from exc


def _issue(value: object, context: str, allowed: frozenset[str] = ISSUE_CODES) -> Issue:
    payload = _object(value, _ISSUE_KEYS, context)
    code = _string(payload["code"], f"{context}.code")
    if code not in allowed:
        _fail(f"{context}.code is not supported by this plan version")
    device = payload["device_id"]
    line = payload["line"]
    return Issue(
        code=code,
        device_id=None if device is None else DeviceId(_string(device, f"{context}.device_id")),
        line=None if line is None else _integer(line, f"{context}.line", minimum=1),
        blocking=_boolean(payload["blocking"], f"{context}.blocking"),
    )


def _duplicate(value: object, context: str) -> DuplicateOccurrence:
    payload = _object(value, _DUPLICATE_KEYS, context)
    evidence = _string(payload["evidence"], f"{context}.evidence")
    if evidence not in ("same_path", "full_sha256"):
        _fail(f"{context}.evidence is unknown")
    return DuplicateOccurrence(
        kept_position=_integer(payload["kept_position"], f"{context}.kept_position"),
        duplicate_position=_integer(payload["duplicate_position"], f"{context}.duplicate_position"),
        evidence=cast(DuplicateEvidence, evidence),
        removed=_boolean(payload["removed"], f"{context}.removed"),
        device_id=DeviceId(_string(payload["device_id"], f"{context}.device_id")),
    )


def _guard(value: object, context: str, *, schema_version: int) -> AudioGuard:
    payload = _object(value, _GUARD_KEYS_V3 if schema_version >= 3 else _GUARD_KEYS, context)
    return AudioGuard(
        fact=_fact(payload["fact"], f"{context}.fact"),
        track_id=TrackId(_string(payload["track_id"], f"{context}.track_id")),
        projected=_boolean(payload["projected"], f"{context}.projected") if schema_version >= 3 else False,
    )


def _pair(
    value: object,
    context: str,
    issue_codes: frozenset[str] = ISSUE_CODES,
    *,
    schema_version: int = 2,
) -> FrozenPairPlan:
    payload = _object(value, _PAIR_KEYS, context)
    leader = payload["leader_device_id"]
    return FrozenPairPlan(
        pair_id=_string(payload["pair_id"], f"{context}.pair_id"),
        mode=cast(PairMode, _string(payload["mode"], f"{context}.mode")),
        leader_device_id=None if leader is None else DeviceId(_string(leader, f"{context}.leader_device_id")),
        left=None if payload["left"] is None else _fact(payload["left"], f"{context}.left", digest_required=True),
        right=None if payload["right"] is None else _fact(payload["right"], f"{context}.right", digest_required=True),
        left_duplicates=cast(DuplicateMode, _string(payload["left_duplicates"], f"{context}.left_duplicates")),
        right_duplicates=cast(DuplicateMode, _string(payload["right_duplicates"], f"{context}.right_duplicates")),
        audio_guards=tuple(
            _guard(item, f"{context}.audio_guards[{index}]", schema_version=schema_version)
            for index, item in enumerate(_array(payload["audio_guards"], f"{context}.audio_guards"))
        ),
        issues=tuple(
            _issue(item, f"{context}.issues[{index}]", issue_codes)
            for index, item in enumerate(_array(payload["issues"], f"{context}.issues"))
        ),
        duplicates=tuple(
            _duplicate(item, f"{context}.duplicates[{index}]")
            for index, item in enumerate(_array(payload["duplicates"], f"{context}.duplicates"))
        ),
    )


def _array(value: object, context: str) -> list[Any]:
    if not isinstance(value, list):
        _fail(f"{context} must be a JSON array")
    return value


def _write_v1(value: object, context: str) -> PlaylistWrite:
    payload = _object(value, _WRITE_KEYS_V1, context)
    return PlaylistWrite(
        pair_id=_string(payload["pair_id"], f"{context}.pair_id"),
        target=_fact(payload["target"], f"{context}.target", digest_required=True),
        output_utf8=_string(payload["output_utf8"], f"{context}.output_utf8"),
        output_sha256=_string(payload["output_sha256"], f"{context}.output_sha256"),
        entries_before=_integer(payload["entries_before"], f"{context}.entries_before"),
        entries_after=_integer(payload["entries_after"], f"{context}.entries_after"),
        merge_removed=_integer(payload["merge_removed"], f"{context}.merge_removed"),
        duplicates_removed=_integer(payload["duplicates_removed"], f"{context}.duplicates_removed"),
    )


def _root(value: object, context: str) -> DeviceRoot:
    payload = _object(value, _ROOT_KEYS, context)
    roles_raw = _array(payload["roles"], f"{context}.roles")
    roles: list[RootRole] = []
    for index, item in enumerate(roles_raw):
        role = _string(item, f"{context}.roles[{index}]")
        try:
            roles.append(RootRole(role))
        except ValueError:
            _fail(f"{context}.roles[{index}] is unknown")
    if not roles:
        _fail(f"{context}.roles must not be empty")
    try:
        return DeviceRoot(
            raw=_string(payload["raw"], f"{context}.raw"),
            slot=_string(payload["slot"], f"{context}.slot"),
            roles=frozenset(roles),
        )
    except InvalidPlaylistSyncPlanError:
        raise
    except Exception as exc:
        raise PlaylistPlanInvalidError(f"{context} is not a valid device root: {exc}") from exc


def _missing_target(value: object, context: str) -> MissingPlaylistTarget:
    payload = _object(value, _MISSING_KEYS, context)
    if _string(payload["kind"], f"{context}.kind") != "missing":
        _fail(f"{context}.kind must be 'missing'")
    try:
        return MissingPlaylistTarget(
            location=_location(payload["location"], f"{context}.location"),
            root=_root(payload["root"], f"{context}.root"),
        )
    except InvalidPlaylistSyncPlanError as exc:
        raise PlaylistPlanInvalidError(str(exc)) from exc


def _pair_ref(value: object, context: str) -> PlaylistRef:
    payload = _object(value, _PAIR_REF_KEYS, context)
    duplicates = _optional_string(payload["duplicates"], f"{context}.duplicates")
    if duplicates not in (None, "off", "report", "remove"):
        _fail(f"{context}.duplicates must be off, report, remove or null")
    try:
        return PlaylistRef(
            playlist_id=_optional_string(payload["playlist_id"], f"{context}.playlist_id"),
            path=_string(payload["path"], f"{context}.path"),
            name=_string(payload["name"], f"{context}.name"),
            duplicates=cast(DuplicateMode, duplicates),
        )
    except Exception as exc:
        raise PlaylistPlanInvalidError(f"{context} is not a valid playlist ref: {exc}") from exc


def _pair_config(value: object, context: str) -> PlaylistPair:
    payload = _object(value, _PAIR_CONFIG_KEYS, context)
    refs_raw = payload["refs"]
    if not isinstance(refs_raw, dict):
        _fail(f"{context}.refs must be a JSON object")
    refs = {
        _string(device_id, f"{context}.refs key"): _pair_ref(ref, f"{context}.refs.{device_id}")
        for device_id, ref in refs_raw.items()
    }
    try:
        return PlaylistPair(
            id=_string(payload["id"], f"{context}.id"),
            name=_string(payload["name"], f"{context}.name"),
            source=PlaylistPairSource(_string(payload["source"], f"{context}.source")),
            matched_by=PlaylistMatchKind(_string(payload["matched_by"], f"{context}.matched_by")),
            enabled=_boolean(payload["enabled"], f"{context}.enabled"),
            refs=refs,
            confidence=_optional_number(payload["confidence"], f"{context}.confidence"),
            master=_optional_string(payload["master"], f"{context}.master"),
        )
    except Exception as exc:
        raise PlaylistPlanInvalidError(f"{context} is not a valid playlist pair: {exc}") from exc


def _link(value: object, context: str) -> CreatedPairLink:
    payload = _object(value, _LINK_KEYS, context)
    expected = None if payload["expected"] is None else _pair_config(payload["expected"], f"{context}.expected")
    try:
        return CreatedPairLink(expected=expected, desired=_pair_config(payload["desired"], f"{context}.desired"))
    except InvalidPlaylistSyncPlanError as exc:
        raise PlaylistPlanInvalidError(str(exc)) from exc


def _write_v2(value: object, context: str) -> PlaylistWrite:
    payload = _object(value, _WRITE_KEYS_V2, context)
    kind_value = _string(payload["kind"], f"{context}.kind")
    try:
        kind = PlaylistWriteKind(kind_value)
    except ValueError:
        _fail(f"{context}.kind is unknown")
    target_raw = payload["target"]
    if kind is PlaylistWriteKind.REPLACE:
        target: FileEvidence | MissingPlaylistTarget = _fact(
            target_raw,
            f"{context}.target",
            digest_required=True,
        )
        if payload["link"] is not None:
            _fail(f"{context}.link must be null for a replacement")
        link = None
    else:
        target = _missing_target(target_raw, f"{context}.target")
        link = None if payload["link"] is None else _link(payload["link"], f"{context}.link")
    try:
        return PlaylistWrite(
            pair_id=_string(payload["pair_id"], f"{context}.pair_id"),
            target=target,
            output_utf8=_string(payload["output_utf8"], f"{context}.output_utf8"),
            output_sha256=_string(payload["output_sha256"], f"{context}.output_sha256"),
            entries_before=_integer(payload["entries_before"], f"{context}.entries_before"),
            entries_after=_integer(payload["entries_after"], f"{context}.entries_after"),
            merge_removed=_integer(payload["merge_removed"], f"{context}.merge_removed"),
            duplicates_removed=_integer(payload["duplicates_removed"], f"{context}.duplicates_removed"),
            kind=kind,
            link=link,
        )
    except InvalidPlaylistSyncPlanError as exc:
        raise PlaylistPlanInvalidError(str(exc)) from exc


def _pairs(plan: FrozenPlaylistPlan) -> list[FrozenPairPlan]:
    return sorted(plan.pairs, key=lambda pair: pair.pair_id)


def _writes(plan: FrozenPlaylistPlan) -> list[PlaylistWrite]:
    return sorted(plan.writes, key=lambda write: (write.pair_id, write.target.location.device_id.value))


def _guard_key(guard: AudioGuard) -> tuple[str, str]:
    return (guard.fact.location.device_id.value, location_keys(guard.fact.location).path_key)


def _issue_key(issue: Issue) -> tuple[str, str, int]:
    return (issue.code, "" if issue.device_id is None else issue.device_id.value, issue.line or 0)


def _duplicate_key(duplicate: DuplicateOccurrence) -> tuple[str, int]:
    return ("" if duplicate.device_id is None else duplicate.device_id.value, duplicate.duplicate_position)


def _location_payload(location: DeviceLocation) -> dict[str, str]:
    return {"device_id": location.device_id.value, "path": location.raw_path}


def _fact_payload(fact: FileEvidence) -> dict[str, object]:
    return {
        "location": _location_payload(fact.location),
        "size": fact.size,
        "modified_at": _format_timestamp(fact.modified_at),
        "sha256": fact.sha256,
    }


def _issue_payload(issue: Issue) -> dict[str, object]:
    return {
        "code": issue.code,
        "device_id": None if issue.device_id is None else issue.device_id.value,
        "line": issue.line,
        "blocking": issue.blocking,
    }


def _duplicate_payload(duplicate: DuplicateOccurrence) -> dict[str, object]:
    if duplicate.device_id is None:
        raise PlaylistPlanInvalidError("a duplicate record requires a device id")
    return {
        "device_id": duplicate.device_id.value,
        "kept_position": duplicate.kept_position,
        "duplicate_position": duplicate.duplicate_position,
        "evidence": duplicate.evidence,
        "removed": duplicate.removed,
    }


def _guard_payload(guard: AudioGuard, schema_version: int) -> dict[str, object]:
    payload: dict[str, object] = {"fact": _fact_payload(guard.fact), "track_id": guard.track_id.value}
    if schema_version >= 3:
        payload["projected"] = guard.projected
    return payload


def _pair_payload(pair: FrozenPairPlan, schema_version: int) -> dict[str, object]:
    return {
        "pair_id": pair.pair_id,
        "mode": pair.mode,
        "leader_device_id": None if pair.leader_device_id is None else pair.leader_device_id.value,
        "left": None if pair.left is None else _fact_payload(pair.left),
        "right": None if pair.right is None else _fact_payload(pair.right),
        "left_duplicates": pair.left_duplicates,
        "right_duplicates": pair.right_duplicates,
        "audio_guards": [_guard_payload(guard, schema_version) for guard in sorted(pair.audio_guards, key=_guard_key)],
        "issues": [_issue_payload(issue) for issue in sorted(pair.issues, key=_issue_key)],
        "duplicates": [_duplicate_payload(duplicate) for duplicate in sorted(pair.duplicates, key=_duplicate_key)],
    }


def _root_payload(root: DeviceRoot) -> dict[str, object]:
    return {"raw": root.raw, "slot": root.slot, "roles": sorted(role.value for role in root.roles)}


def _missing_payload(target: MissingPlaylistTarget) -> dict[str, object]:
    return {
        "kind": "missing",
        "location": _location_payload(target.location),
        "root": _root_payload(target.root),
    }


def _pair_config_payload(pair: PlaylistPair) -> dict[str, object]:
    return playlist_pair_payload(pair)


def _link_payload(link: CreatedPairLink) -> dict[str, object]:
    return {
        "expected": None if link.expected is None else _pair_config_payload(link.expected),
        "desired": _pair_config_payload(link.desired),
    }


def _write_payload(write: PlaylistWrite, schema_version: int) -> dict[str, object]:
    target_payload = (
        _missing_payload(write.target)
        if isinstance(write.target, MissingPlaylistTarget)
        else _fact_payload(write.target)
    )
    payload: dict[str, object] = {
        "pair_id": write.pair_id,
        "target": target_payload,
        "output_utf8": write.output_utf8,
        "output_sha256": write.output_sha256,
        "entries_before": write.entries_before,
        "entries_after": write.entries_after,
        "merge_removed": write.merge_removed,
        "duplicates_removed": write.duplicates_removed,
    }
    if schema_version >= 2:
        payload["kind"] = write.kind.value
        payload["link"] = None if write.link is None else _link_payload(write.link)
    return payload


def encode_plan(plan: FrozenPlaylistPlan) -> str:
    """Encode a sealed plan into compact canonical UTF-8 JSON."""
    if type(plan) is not FrozenPlaylistPlan:
        raise PlaylistPlanInvalidError("only a FrozenPlaylistPlan can be encoded")
    payload = {
        "schema_version": plan.schema_version,
        "algorithm_version": plan.algorithm_version,
        "plan_id": plan.plan_id,
        "created_at": _format_timestamp(plan.created_at),
        "left_device_id": plan.left_device_id.value,
        "right_device_id": plan.right_device_id.value,
        "requested_pair_id": plan.requested_pair_id,
        "config_fingerprint": plan.config_fingerprint,
        "pairs": [_pair_payload(pair, plan.schema_version) for pair in _pairs(plan)],
        "writes": [_write_payload(write, plan.schema_version) for write in _writes(plan)],
    }
    artifact = dumps_json(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    if len(artifact.encode("utf-8")) > MAX_PLAN_ARTIFACT_BYTES:
        raise PlaylistPlanLimitError(f"plan artifact exceeds {MAX_PLAN_ARTIFACT_BYTES} bytes")
    return artifact


def artifact_sha256(artifact: str | bytes) -> str:
    data = artifact.encode("utf-8") if isinstance(artifact, str) else artifact
    return hashlib.sha256(data).hexdigest()


def _loads_strict(text: str) -> object:
    def pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                _fail(f"duplicate JSON key: {key!r}")
            result[key] = value
        return result

    def constant(value: str) -> None:
        _fail(f"non-finite JSON number: {value}")

    try:
        return json.loads(text, object_pairs_hook=pairs_hook, parse_constant=constant)
    except PlaylistPlanInvalidError:
        raise
    except (json.JSONDecodeError, ValueError) as exc:
        raise PlaylistPlanInvalidError(f"plan artifact is not valid JSON: {exc}") from exc


def decode_plan(
    artifact: str | bytes,
    *,
    expected_plan_id: str | None = None,
) -> FrozenPlaylistPlan:
    """Strictly decode and re-canonicalize a plan artifact."""
    if isinstance(artifact, bytes):
        if len(artifact) > MAX_PLAN_ARTIFACT_BYTES:
            raise PlaylistPlanLimitError(f"plan artifact exceeds {MAX_PLAN_ARTIFACT_BYTES} bytes")
        try:
            text = artifact.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PlaylistPlanInvalidError("plan artifact is not valid UTF-8") from exc
    elif isinstance(artifact, str):
        text = artifact
        if len(artifact.encode("utf-8")) > MAX_PLAN_ARTIFACT_BYTES:
            raise PlaylistPlanLimitError(f"plan artifact exceeds {MAX_PLAN_ARTIFACT_BYTES} bytes")
    else:
        raise PlaylistPlanInvalidError("plan artifact must be text or bytes")

    payload = _object(_loads_strict(text), _PLAN_KEYS, "plan")
    plan_id = _string(payload["plan_id"], "plan.plan_id")
    if _PLAN_ID.fullmatch(plan_id) is None:
        _fail("plan.plan_id must be lowercase UUID4 hex")
    if expected_plan_id is not None and plan_id != expected_plan_id:
        _fail("embedded plan id does not match the expected plan id")
    pairs_value = _array(payload["pairs"], "plan.pairs")
    writes_value = _array(payload["writes"], "plan.writes")
    schema_version = _integer(payload["schema_version"], "plan.schema_version")
    algorithm_version = _integer(payload["algorithm_version"], "plan.algorithm_version")
    if (schema_version, algorithm_version) not in ((1, 1), (2, 2), (3, 3)):
        _fail("plan version is unsupported")
    fingerprint = _digest(payload["config_fingerprint"], "plan.config_fingerprint")
    if fingerprint is None:
        _fail("plan.config_fingerprint is required")
    try:
        plan = FrozenPlaylistPlan(
            schema_version=cast(Literal[1, 2, 3], schema_version),
            algorithm_version=cast(Literal[1, 2, 3], algorithm_version),
            plan_id=plan_id,
            created_at=_timestamp(payload["created_at"], "plan.created_at"),
            left_device_id=DeviceId(_string(payload["left_device_id"], "plan.left_device_id")),
            right_device_id=DeviceId(_string(payload["right_device_id"], "plan.right_device_id")),
            requested_pair_id=None
            if payload["requested_pair_id"] is None
            else _string(payload["requested_pair_id"], "plan.requested_pair_id"),
            config_fingerprint=fingerprint,
            pairs=tuple(
                _pair(
                    item,
                    f"plan.pairs[{index}]",
                    _V1_ISSUE_CODES if schema_version == 1 else ISSUE_CODES,
                    schema_version=schema_version,
                )
                for index, item in enumerate(pairs_value)
            ),
            writes=tuple(
                (_write_v1 if schema_version == 1 else _write_v2)(item, f"plan.writes[{index}]")
                for index, item in enumerate(writes_value)
            ),
        )
    except InvalidPlaylistSyncPlanError as exc:
        raise PlaylistPlanInvalidError(f"plan model is invalid: {exc}") from exc
    except Exception as exc:
        raise PlaylistPlanInvalidError(f"plan model is invalid: {exc}") from exc

    canonical = encode_plan(plan)
    if canonical != text:
        raise PlaylistPlanInvalidError("plan artifact is not in canonical order or form")
    return plan


def _report_fail(message: str) -> NoReturn:
    raise DiscoveryReportInvalidError(message)


def _report_object(value: object, keys: set[str], context: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _report_fail(f"{context} must be a JSON object")
    actual = set(cast(dict[str, Any], value))
    if actual != keys:
        missing = sorted(keys - actual)
        extra = sorted(actual - keys)
        _report_fail(f"{context} has wrong fields (missing={missing}, extra={extra})")
    return cast(dict[str, Any], value)


def _report_string(value: object, context: str) -> str:
    if not isinstance(value, str) or not value:
        _report_fail(f"{context} must be a non-empty string")
    return value


def _report_boolean(value: object, context: str) -> bool:
    if type(value) is not bool:
        _report_fail(f"{context} must be a boolean")
    return value


def _report_integer(value: object, context: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        _report_fail(f"{context} must be an integer >= {minimum}")
    return value


def _report_candidate(value: object, context: str) -> PlaylistCandidate:
    payload = _report_object(value, _REPORT_CANDIDATE_KEYS, context)
    identities_raw = payload["identities"]
    if not isinstance(identities_raw, list) or any(not isinstance(item, str) or not item for item in identities_raw):
        _report_fail(f"{context}.identities must be an array of non-empty strings")
    if identities_raw != sorted(identities_raw):
        _report_fail(f"{context}.identities must be sorted")
    playlist_id = payload["playlist_id"]
    if playlist_id is not None and not isinstance(playlist_id, str):
        _report_fail(f"{context}.playlist_id must be a string or null")
    try:
        return PlaylistCandidate(
            device_id=DeviceId(_report_string(payload["device_id"], f"{context}.device_id")),
            location=DeviceLocation(
                device_id=DeviceId(_report_string(payload["device_id"], f"{context}.device_id")),
                raw_path=_report_string(payload["path"], f"{context}.path"),
            ),
            name=_report_string(payload["name"], f"{context}.name"),
            playlist_id=None if playlist_id is None else PlaylistId(playlist_id),
            identities=frozenset(identities_raw),
            complete=_report_boolean(payload["complete"], f"{context}.complete"),
            reserved=_report_boolean(payload["reserved"], f"{context}.reserved"),
            verified=_report_boolean(payload["verified"], f"{context}.verified"),
        )
    except Exception as exc:
        raise DiscoveryReportInvalidError(f"{context} is not a valid candidate: {exc}") from exc


def _report_proposal(value: object, context: str) -> PlaylistPairProposal:
    payload = _report_object(value, _REPORT_PROPOSAL_KEYS, context)
    pair_id = _report_string(payload["pair_id"], f"{context}.pair_id")
    matched_by = _report_string(payload["matched_by"], f"{context}.matched_by")
    status = _report_string(payload["status"], f"{context}.status")
    if _AUTO_PAIR_ID.fullmatch(pair_id) is None:
        _report_fail(f"{context}.pair_id is not an automatic pair id")
    if matched_by not in ("name", "content"):
        _report_fail(f"{context}.matched_by is unknown")
    if status not in ("eligible", "ambiguous", "unverified"):
        _report_fail(f"{context}.status is unknown")
    left = _report_candidate(payload["left"], f"{context}.left")
    right = _report_candidate(payload["right"], f"{context}.right")
    if discovery_pair_id(left, right) != pair_id:
        _report_fail(f"{context}.pair_id does not match its candidate sides")
    try:
        return PlaylistPairProposal(
            pair_id=pair_id,
            left=left,
            right=right,
            score_bps=_report_integer(payload["score_bps"], f"{context}.score_bps"),
            matched_by=cast(Literal["name", "content"], matched_by),
            status=cast(Literal["eligible", "ambiguous", "unverified"], status),
        )
    except Exception as exc:
        raise DiscoveryReportInvalidError(f"{context} is not a valid proposal: {exc}") from exc


def _candidate_payload(candidate: PlaylistCandidate) -> dict[str, object]:
    return {
        "complete": candidate.complete,
        "device_id": candidate.device_id.value,
        "identities": sorted(candidate.identities),
        "name": candidate.name,
        "path": candidate.location.raw_path,
        "playlist_id": None if candidate.playlist_id is None else candidate.playlist_id.value,
        "reserved": candidate.reserved,
        "verified": candidate.verified,
    }


def _proposal_payload(proposal: PlaylistPairProposal) -> dict[str, object]:
    return {
        "left": _candidate_payload(proposal.left),
        "right": _candidate_payload(proposal.right),
        "pair_id": proposal.pair_id,
        "score_bps": proposal.score_bps,
        "matched_by": proposal.matched_by,
        "status": proposal.status,
    }


def encode_discovery_proposal(proposal: PlaylistPairProposal) -> str:
    """Encode one discovery proposal as canonical JSON for the report ledger."""
    if type(proposal) is not PlaylistPairProposal:
        raise DiscoveryReportInvalidError("only a PlaylistPairProposal can be encoded")
    return dumps_json(
        _proposal_payload(proposal),
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def decode_discovery_proposal(artifact: str | bytes) -> PlaylistPairProposal:
    """Strictly decode one stored discovery proposal."""
    if isinstance(artifact, bytes):
        try:
            text = artifact.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DiscoveryReportInvalidError("discovery proposal is not valid UTF-8") from exc
    elif isinstance(artifact, str):
        text = artifact
    else:
        raise DiscoveryReportInvalidError("discovery proposal must be text or bytes")
    try:
        proposal = _report_proposal(_loads_strict(text), "proposal")
    except PlaylistPlanInvalidError as exc:
        raise DiscoveryReportInvalidError(str(exc)) from exc
    if encode_discovery_proposal(proposal) != text:
        raise DiscoveryReportInvalidError("discovery proposal is not in canonical order or form")
    return proposal


def encode_discovery_report(report: DiscoveryReport) -> str:
    """Encode a discovery report as compact canonical JSON for persistence."""
    from syncope.application.playlists.sync.discovery import DiscoveryReport

    if type(report) is not DiscoveryReport:
        raise DiscoveryReportInvalidError("only a DiscoveryReport can be encoded")
    payload = {
        "complete": report.complete,
        "proposals": [_proposal_payload(proposal) for proposal in report.proposals],
        "saved_count": report.saved_count,
    }
    artifact = dumps_json(
        payload,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    if len(artifact.encode("utf-8")) > MAX_DISCOVERY_REPORT_BYTES:
        raise DiscoveryReportInvalidError(f"discovery report exceeds {MAX_DISCOVERY_REPORT_BYTES} bytes")
    return artifact


def decode_discovery_report(artifact: str | bytes) -> DiscoveryReport:
    """Strictly decode a canonical discovery report artifact."""
    from syncope.application.playlists.sync.discovery import DiscoveryReport

    if isinstance(artifact, bytes):
        if len(artifact) > MAX_DISCOVERY_REPORT_BYTES:
            raise DiscoveryReportInvalidError(f"discovery report exceeds {MAX_DISCOVERY_REPORT_BYTES} bytes")
        try:
            text = artifact.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DiscoveryReportInvalidError("discovery report is not valid UTF-8") from exc
    elif isinstance(artifact, str):
        text = artifact
        if len(artifact.encode("utf-8")) > MAX_DISCOVERY_REPORT_BYTES:
            raise DiscoveryReportInvalidError(f"discovery report exceeds {MAX_DISCOVERY_REPORT_BYTES} bytes")
    else:
        raise DiscoveryReportInvalidError("discovery report must be text or bytes")
    try:
        payload = _report_object(_loads_strict(text), _REPORT_KEYS, "report")
    except PlaylistPlanInvalidError as exc:
        raise DiscoveryReportInvalidError(str(exc)) from exc
    proposals_raw = payload["proposals"]
    if not isinstance(proposals_raw, list):
        _report_fail("report.proposals must be a JSON array")
    try:
        report = DiscoveryReport(
            proposals=tuple(
                _report_proposal(item, f"report.proposals[{index}]") for index, item in enumerate(proposals_raw)
            ),
            saved_count=_report_integer(payload["saved_count"], "report.saved_count"),
            complete=_report_boolean(payload["complete"], "report.complete"),
        )
    except DiscoveryReportInvalidError:
        raise
    except Exception as exc:
        raise DiscoveryReportInvalidError(f"report model is invalid: {exc}") from exc
    canonical = encode_discovery_report(report)
    if canonical != text:
        raise DiscoveryReportInvalidError("discovery report is not in canonical order or form")
    return report


__all__ = [
    "MAX_DISCOVERY_REPORT_BYTES",
    "MAX_PLAN_ARTIFACT_BYTES",
    "artifact_sha256",
    "decode_discovery_proposal",
    "decode_discovery_report",
    "decode_plan",
    "encode_discovery_proposal",
    "encode_discovery_report",
    "encode_plan",
]
