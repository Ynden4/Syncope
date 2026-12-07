"""Strict canonical codec: round-trip, tamper detection and schema refusals."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from factories.devices import make_android_device, make_root, make_windows_device
from factories.paths import make_canonical, make_location
from syncope.application.catalog_sync import compute_plan_fingerprint, decode_plan, encode_plan
from syncope.application.catalog_sync.errors import InvalidSyncPlanError
from syncope.domain.sync.errors import InvalidSyncActionError
from syncope.domain.sync.models import (
    FileEvidence,
    FileStructureMode,
    FrozenSyncPlan,
    ResolvedSyncScope,
    SyncAction,
    SyncActionKind,
    SyncFileDelete,
    SyncSlotScope,
    SyncTopology,
)

_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
_FP = "a" * 64


def _plan(*, actions=None, plan_id: str = "c" * 32, created_at: datetime = _NOW) -> FrozenSyncPlan:
    pc = make_windows_device(roots=(make_root(r"C:\Music", "music"),), target_root=make_root(r"C:\Music", "music"))
    phone = make_android_device(
        roots=(make_root("/storage/emulated/0/Music", "music"),),
        target_root=make_root("/storage/emulated/0/Music", "music"),
    )
    scope = ResolvedSyncScope(
        mode="all",
        slots=(
            SyncSlotScope(
                slot="music",
                left_roots=pc.roots,
                right_roots=phone.roots,
                left_target=pc.roots[0],
                right_target=phone.roots[0],
            ),
        ),
    )
    action = SyncAction(
        kind=SyncActionKind.COPY,
        path=make_canonical("music", "Artist/unicode song.mp3"),
        source=make_location("pc", r"C:\Music\Artist\unicode song.mp3"),
        target=make_location("phone", "/storage/emulated/0/Music/Artist/unicode song.mp3"),
        expected_size=10,
        expected_modified_at=_NOW,
        expected_sha256="b" * 64,
    )
    plan = FrozenSyncPlan(
        topology=SyncTopology.MASTER_PC,
        actions=tuple(actions if actions is not None else (action,)),
        conflicts=(),
        plan_id=plan_id,
        created_at=created_at,
        left_device_id=pc.device_id,
        right_device_id=phone.device_id,
        leader_device_id=pc.device_id,
        structure_mode=FileStructureMode.PRESERVE_TREE,
        scope=scope,
        config_fingerprint=_FP,
        left_fingerprint=_FP,
        right_fingerprint=_FP,
        plan_fingerprint="0" * 64,
        observations_complete=True,
    )
    return replace(plan, plan_fingerprint=compute_plan_fingerprint(plan))


def test_round_trip_is_canonical_and_preserves_unicode() -> None:
    plan = _plan()
    encoded = encode_plan(plan)
    decoded = decode_plan(encoded)
    assert decoded == plan
    assert encode_plan(decoded) == encoded
    assert json.loads(encoded)["actions"][0]["path"]["relative_path"] == "Artist/unicode song.mp3"


def test_ascii_encoding_escapes_non_ascii_payload_bytes() -> None:
    plan = _plan()
    action = replace(
        plan.actions[0],
        path=make_canonical("music", "Artist/Дорожка.mp3"),
        source=make_location("pc", r"C:\Music\Artist\Дорожка.mp3"),
        target=make_location("phone", "/storage/emulated/0/Music/Artist/Дорожка.mp3"),
    )
    cyrillic = replace(plan, actions=(action,))
    cyrillic = replace(cyrillic, plan_fingerprint=compute_plan_fingerprint(cyrillic))

    encoded = encode_plan(cyrillic)

    assert "Дорожка" not in encoded
    assert "\\u0414\\u043e\\u0440\\u043e\\u0436\\u043a\\u0430" in encoded
    assert decode_plan(encoded) == cyrillic


def test_plan_id_and_creation_time_are_not_part_of_the_digest() -> None:
    plan = _plan()
    changed = replace(plan, plan_id="d" * 32, created_at=datetime(2027, 2, 2, tzinfo=UTC))
    assert compute_plan_fingerprint(changed) == compute_plan_fingerprint(plan)


def test_action_order_does_not_change_the_digest() -> None:
    plan = _plan()
    action = plan.actions[0]
    other = replace(
        action,
        path=make_canonical("music", "Z/song.mp3"),
        source=make_location("pc", r"C:\Music\Z\song.mp3"),
        target=make_location("phone", "/storage/emulated/0/Music/Z/song.mp3"),
    )
    forward = _plan(actions=(action, other))
    backward = _plan(actions=(other, action))
    assert compute_plan_fingerprint(forward) == compute_plan_fingerprint(backward)


def test_tampered_payload_is_rejected() -> None:
    plan = _plan()
    payload = json.loads(encode_plan(plan))
    payload["actions"][0]["expected_size"] = 999
    with pytest.raises(InvalidSyncPlanError):
        decode_plan(json.dumps(payload))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda payload: payload.pop("scope"),
        lambda payload: payload.update({"unknown": True}),
        lambda payload: payload.update({"schema_version": 2}),
        lambda payload: payload.update({"algorithm_version": 1}),
        lambda payload: payload.update({"algorithm_version": True}),
        lambda payload: payload["actions"][0].update({"kind": "delete"}),
        lambda payload: payload["actions"][0].update({"expected_size": True}),
        lambda payload: payload["actions"][0].update({"expected_size": "10"}),
        lambda payload: payload["actions"][0].update({"expected_modified_at": "2026-01-01T12:00:00"}),
        lambda payload: payload.update({"plan_id": "C" * 32}),
        lambda payload: payload.update({"observations_complete": 1}),
        lambda payload: payload["scope"].update({"mode": "everything"}),
        lambda payload: payload["counts"].update({"metadata_match": -1}),
        lambda payload: payload["actions"][0]["path"].update({"relative_path": "../escape.mp3"}),
    ],
)
def test_malformed_payload_is_rejected(mutate) -> None:
    payload = json.loads(encode_plan(_plan()))
    mutate(payload)
    with pytest.raises(InvalidSyncPlanError):
        decode_plan(json.dumps(payload))


def test_duplicate_json_keys_and_nan_are_rejected() -> None:
    payload = encode_plan(_plan())
    duplicate = payload.replace('"topology":"master_pc"', '"topology":"master_pc","topology":"master_pc"')
    with pytest.raises(InvalidSyncPlanError):
        decode_plan(duplicate)
    with pytest.raises(InvalidSyncPlanError):
        decode_plan(payload.replace('"metadata_match":0', '"metadata_match":NaN'))


def test_legacy_payload_without_scope_is_rejected() -> None:
    legacy = {
        "version": 1,
        "plan_id": "c" * 32,
        "topology": "master_pc",
        "actions": [],
        "conflicts": [],
    }
    with pytest.raises(InvalidSyncPlanError):
        decode_plan(json.dumps(legacy))


def test_encoder_refuses_a_stale_digest() -> None:
    plan = _plan()
    stale = replace(plan, plan_fingerprint="e" * 64)
    with pytest.raises(InvalidSyncPlanError):
        encode_plan(stale)


def test_wire_schema_version_ascii_and_timestamp_shape() -> None:
    encoded = encode_plan(_plan())
    payload = json.loads(encoded)
    assert payload["schema_version"] == 1
    assert payload["algorithm_version"] == 2
    assert payload["created_at"].endswith(".000000Z")
    assert encoded.isascii()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda payload: payload.pop("schema_version"),
        lambda payload: payload.update({"schema_version": 2}),
        lambda payload: payload["actions"][0].update({"expected_modified_at": "2026-01-01T12:00:00Z"}),
        lambda payload: payload["conflicts"][0].update({"reason": "legacy_state_mismatch"}),
        lambda payload: payload["conflicts"][0].update({"resolution": "choose_newest"}),
    ],
)
def test_wire_schema_refuses_unknown_versions_and_enums(mutate) -> None:
    plan = _plan()
    payload = json.loads(encode_plan(plan))
    # Seed one minimal conflict so enum mutations have a target.
    payload["conflicts"] = [
        {
            "path": {"slot": "music", "relative_path": "Artist/conflict.mp3"},
            "left": payload["left_device_id"],
            "right": payload["right_device_id"],
            "left_evidence": [],
            "right_evidence": [],
            "reason": "occupied_target",
            "resolution": "unresolved",
            "preferred_device_id": None,
        }
    ]
    mutate(payload)
    with pytest.raises(InvalidSyncPlanError):
        decode_plan(json.dumps(payload))


def test_v2_delete_action_round_trip_and_schema() -> None:
    plan = _plan()
    delete = SyncFileDelete(
        path=make_canonical("music", "Artist/old.mp3"),
        target=FileEvidence(
            location=make_location("phone", "/storage/emulated/0/Music/Artist/old.mp3"),
            size=7,
            modified_at=_NOW,
            sha256="d" * 64,
        ),
        leader_device_id=plan.left_device_id,
        proof="exact_locations",
    )
    v2 = replace(
        plan,
        algorithm_version=3,
        delete_actions=(delete,),
        plan_fingerprint="0" * 64,
    )
    v2 = replace(v2, plan_fingerprint=compute_plan_fingerprint(v2))
    encoded = encode_plan(v2)
    payload = json.loads(encoded)
    assert payload["schema_version"] == 2
    assert payload["algorithm_version"] == 3
    assert payload["delete_actions"][0]["proof"] == "exact_locations"
    assert payload["delete_actions"][0]["target"]["location"]["path"] == "/storage/emulated/0/Music/Artist/old.mp3"
    decoded = decode_plan(encoded)
    assert decoded == v2
    assert encode_plan(decoded) == encoded
    assert decoded.ledger_action_count == len(decoded.actions) + 1


def test_v1_payload_has_no_delete_actions_key() -> None:
    payload = json.loads(encode_plan(_plan()))
    assert "delete_actions" not in payload
    assert payload["schema_version"] == 1
    assert payload["algorithm_version"] == 2


def test_algorithm_v2_may_not_carry_delete_actions() -> None:
    plan = _plan()
    delete = SyncFileDelete(
        path=make_canonical("music", "Artist/old.mp3"),
        target=FileEvidence(
            location=make_location("phone", "/storage/emulated/0/Music/Artist/old.mp3"),
            size=7,
            modified_at=_NOW,
        ),
        leader_device_id=plan.left_device_id,
        proof="exact_locations",
    )
    with pytest.raises(InvalidSyncActionError):
        replace(plan, delete_actions=(delete,))
