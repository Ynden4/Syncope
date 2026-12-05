"""Schema-v2 DELETE codec coverage (separate gate for M10)."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from test_codec import _NOW, _plan

from factories.paths import make_canonical, make_location
from syncope.application.catalog_sync import compute_plan_fingerprint, decode_plan, encode_plan
from syncope.domain.sync.errors import InvalidSyncActionError
from syncope.domain.sync.models import FileEvidence, SyncFileDelete


def test_v2_delete_action_round_trip() -> None:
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
    v2 = replace(plan, algorithm_version=3, delete_actions=(delete,), plan_fingerprint="0" * 64)
    v2 = replace(v2, plan_fingerprint=compute_plan_fingerprint(v2))
    encoded = encode_plan(v2)
    payload = json.loads(encoded)
    assert payload["schema_version"] == 2
    assert payload["algorithm_version"] == 3
    assert payload["delete_actions"][0]["proof"] == "exact_locations"
    assert decode_plan(encoded) == v2
    assert decode_plan(encoded).ledger_action_count == len(v2.actions) + 1


def test_v1_has_no_delete_actions_key() -> None:
    payload = json.loads(encode_plan(_plan()))
    assert payload["schema_version"] == 1
    assert "delete_actions" not in payload


def test_delete_proof_must_match_layout() -> None:
    plan = _plan()
    delete = SyncFileDelete(
        path=make_canonical("music", "Artist/old.mp3"),
        target=FileEvidence(
            location=make_location("phone", "/storage/emulated/0/Music/Artist/old.mp3"),
            size=7,
            modified_at=_NOW,
        ),
        leader_device_id=plan.left_device_id,
        proof="recursive_names",
    )
    with pytest.raises(InvalidSyncActionError):
        replace(
            plan,
            algorithm_version=3,
            delete_actions=(delete,),
            plan_fingerprint="0" * 64,
        )
