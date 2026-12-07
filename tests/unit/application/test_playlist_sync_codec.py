"""Canonical plan codec tests: round-trip, ordering and strict rejection."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import cast
from uuid import uuid4

import pytest

from factories.paths import make_location
from factories.playlist_plans import digest, fact, make_pair, make_plan, make_write
from syncope.application.playlists.sync.codec import (
    MAX_PLAN_ARTIFACT_BYTES,
    artifact_sha256,
    decode_discovery_report,
    decode_plan,
    encode_discovery_report,
    encode_plan,
)
from syncope.application.playlists.sync.discovery import (
    DiscoveryReport,
    PlaylistCandidate,
    PlaylistPairProposal,
    discovery_pair_id,
)
from syncope.application.playlists.sync.errors import (
    DiscoveryReportInvalidError,
    PlaylistPlanInvalidError,
    PlaylistPlanLimitError,
)
from syncope.application.playlists.sync.models import (
    AudioGuard,
    CreatedPairLink,
    DuplicateOccurrence,
    FrozenPairPlan,
    FrozenPlaylistPlan,
    Issue,
    MissingPlaylistTarget,
    PlaylistWrite,
    PlaylistWriteKind,
)
from syncope.config.converters import to_playlist_pairs
from syncope.config.pairs import PlaylistPairsConfig
from syncope.domain.devices.models import DeviceId, DeviceRoot
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.models import PlaylistId
from syncope.domain.tracks.models import TrackId


def full_plan():
    pair = make_pair(
        mode="master",
        leader_device_id=DeviceId("pc"),
        issues=(Issue("playlist_missing", DeviceId("pc"), 2, False),),
        duplicates=(DuplicateOccurrence(0, 2, "same_path", True, DeviceId("pc")),),
        audio_guards=(AudioGuard(fact=fact("pc", r"C:\Music\A.flac"), track_id=TrackId("track-a")),),
    )
    output = "#EXTM3U\nC:\\Music\\A.flac\n"
    write = make_write(pair_id="pair-1", target=pair.left, output=output)
    return make_plan(pairs=(pair,), writes=(write,))


def test_empty_plan_round_trips() -> None:
    plan = make_plan(pairs=(), writes=())
    artifact = encode_plan(plan)
    assert decode_plan(artifact) == plan
    assert artifact == encode_plan(decode_plan(artifact))
    assert artifact_sha256(artifact) == artifact_sha256(artifact.encode("utf-8"))


def test_full_plan_round_trips_with_all_sections() -> None:
    plan = full_plan()
    artifact = encode_plan(plan)
    decoded = decode_plan(artifact)
    assert decoded == plan
    assert decoded.pairs[0].audio_guards == plan.pairs[0].audio_guards
    assert decoded.pairs[0].issues == plan.pairs[0].issues
    assert decoded.pairs[0].duplicates == plan.pairs[0].duplicates
    assert decoded.writes[0].output_utf8 == "#EXTM3U\nC:\\Music\\A.flac\n"


def test_create_plan_round_trips_with_link_and_absent_target() -> None:
    source = fact("pc", r"C:\Music\Lists\Mix.m3u8")
    target = make_location("phone", "/storage/emulated/0/Music/Lists/Mix.m3u8")
    desired = to_playlist_pairs(
        PlaylistPairsConfig.model_validate(
            {
                "schema_version": 1,
                "pairs": [
                    {
                        "id": "created-1",
                        "name": "Mix",
                        "source": "auto",
                        "confidence": None,
                        "matched_by": "created",
                        "master": None,
                        "enabled": True,
                        "refs": {
                            "pc": {"path": source.location.raw_path, "name": "Mix"},
                            "phone": {"path": target.raw_path, "name": "Mix"},
                        },
                    }
                ],
            }
        )
    ).pairs[0]
    output = "#EXTM3U\n/storage/emulated/0/Music/A.flac\n"
    pair = FrozenPairPlan(
        pair_id="created-1",
        mode="bidirectional",
        leader_device_id=None,
        left=source,
        right=None,
        left_duplicates="off",
        right_duplicates="off",
    )
    write = PlaylistWrite(
        pair_id="created-1",
        target=MissingPlaylistTarget(
            location=target,
            root=DeviceRoot(raw="/storage/emulated/0/Music", slot="music"),
        ),
        output_utf8=output,
        output_sha256=digest(output),
        entries_before=0,
        entries_after=1,
        merge_removed=0,
        duplicates_removed=0,
        kind=PlaylistWriteKind.CREATE,
        link=CreatedPairLink(expected=None, desired=desired),
    )
    plan = make_plan(pairs=(pair,), writes=(write,))
    artifact = encode_plan(plan)
    assert decode_plan(artifact) == plan
    assert '"kind":"create"' in artifact
    assert '"expected":null' in artifact


def test_artifact_encoding_keeps_non_ascii_literally() -> None:
    output = "#EXTM3U\nC:\\Music\\Дорожка.flac\n"
    pair = make_pair(
        left=fact("pc", r"C:\Music\Lists\Дорожка.m3u8"),
        right=fact("phone", "/storage/emulated/0/Music/Lists/Дорожка.m3u8"),
    )
    plan = make_plan(pairs=(pair,), writes=(make_write(target=pair.left, output=output),))

    artifact = encode_plan(plan)

    assert "Дорожка" in artifact
    assert "\\u0414" not in artifact
    assert decode_plan(artifact) == plan


def test_schema_v1_artifact_decodes_to_replace_only_plan() -> None:
    plan = full_plan()
    legacy = replace(plan, schema_version=1, algorithm_version=1)
    artifact = encode_plan(legacy)
    payload = json.loads(artifact)
    assert payload["schema_version"] == 1
    assert "kind" not in payload["writes"][0]
    assert "link" not in payload["writes"][0]
    decoded = decode_plan(artifact)
    assert decoded.schema_version == 1
    assert decoded.writes[0].kind.value == "replace"
    assert decoded.writes[0].link is None


def test_schema_v1_rejects_v2_only_issue_codes() -> None:
    plan = full_plan()
    pair = replace(
        plan.pairs[0],
        issues=(Issue("playlist_create_no_target", DeviceId("pc"), None, False),),
    )
    legacy = replace(plan, schema_version=1, algorithm_version=1, pairs=(pair,))
    with pytest.raises(PlaylistPlanInvalidError):
        decode_plan(encode_plan(legacy))


def test_artifact_is_compact_sorted_json_and_six_digit_utc() -> None:
    artifact = encode_plan(full_plan())
    assert " " not in artifact
    assert "\n" not in artifact
    payload = json.loads(artifact)
    assert list(payload) == sorted(payload)
    assert payload["created_at"].endswith(".000000Z")
    assert payload["plan_id"] == payload["plan_id"].lower()


def test_decode_rejects_noncanonical_array_order() -> None:
    first = make_pair(pair_id="a")
    second = make_pair(pair_id="b")
    plan = make_plan(pairs=(first, second), writes=())
    artifact = encode_plan(plan)
    payload = json.loads(artifact)
    payload["pairs"] = list(reversed(payload["pairs"]))
    noncanonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    with pytest.raises(PlaylistPlanInvalidError, match="canonical"):
        decode_plan(noncanonical)


def test_decode_rejects_unknown_and_missing_fields() -> None:
    artifact = encode_plan(full_plan())
    payload = json.loads(artifact)
    payload["extra"] = 1
    with pytest.raises(PlaylistPlanInvalidError, match="wrong fields"):
        decode_plan(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    payload = json.loads(artifact)
    del payload["writes"]
    with pytest.raises(PlaylistPlanInvalidError, match="wrong fields"):
        decode_plan(json.dumps(payload, sort_keys=True, separators=(",", ":")))


def test_decode_rejects_duplicate_json_keys() -> None:
    artifact = encode_plan(full_plan())
    duplicated = artifact.replace('"schema_version":2', '"schema_version":2,"schema_version":2', 1)
    with pytest.raises(PlaylistPlanInvalidError, match="duplicate JSON key"):
        decode_plan(duplicated)


def test_decode_rejects_embedded_plan_id_mismatch_and_bad_id() -> None:
    plan = full_plan()
    artifact = encode_plan(plan)
    with pytest.raises(PlaylistPlanInvalidError, match="expected plan id"):
        decode_plan(artifact, expected_plan_id=uuid4().hex)
    bad = artifact.replace(plan.plan_id, "0" * 32, 1)
    with pytest.raises(PlaylistPlanInvalidError):
        decode_plan(bad)


def test_decode_rejects_bad_digest_and_timestamp() -> None:
    artifact = encode_plan(full_plan())
    bad_digest = artifact.replace('"config_fingerprint":"' + digest("config") + '"', '"config_fingerprint":"ABC"', 1)
    with pytest.raises(PlaylistPlanInvalidError, match="SHA-256"):
        decode_plan(bad_digest)
    bad_time = artifact.replace("2026-01-01T12:00:00.000000Z", "2026-01-01T12:00:00Z", 1)
    with pytest.raises(PlaylistPlanInvalidError, match="timestamp"):
        decode_plan(bad_time)


def test_decode_rejects_oversized_artifact_before_parsing() -> None:
    with pytest.raises(PlaylistPlanLimitError):
        decode_plan(b"x" * (MAX_PLAN_ARTIFACT_BYTES + 1))


def test_encode_rejects_non_plan_objects() -> None:
    with pytest.raises(PlaylistPlanInvalidError):
        encode_plan(cast(FrozenPlaylistPlan, object()))


def discovery_report() -> DiscoveryReport:
    left = PlaylistCandidate(
        device_id=DeviceId("pc"),
        location=DeviceLocation(DeviceId("pc"), r"C:\Music\Playlists\Mix.m3u8"),
        name="Mix",
        playlist_id=PlaylistId("left-id"),
        identities=frozenset({digest("a"), digest("b")}),
        complete=True,
    )
    right = PlaylistCandidate(
        device_id=DeviceId("phone"),
        location=DeviceLocation(DeviceId("phone"), "/storage/emulated/0/Music/Playlists/Mix.m3u8"),
        name="Mix",
        playlist_id=PlaylistId("right-id"),
        identities=frozenset({digest("a"), digest("b")}),
        complete=True,
    )
    proposal = PlaylistPairProposal(
        pair_id=discovery_pair_id(left, right),
        left=left,
        right=right,
        score_bps=10_000,
        matched_by="content",
        status="eligible",
    )
    return DiscoveryReport(proposals=(proposal,), saved_count=1, complete=True)


def test_discovery_report_round_trips_through_canonical_json() -> None:
    report = discovery_report()
    artifact = encode_discovery_report(report)
    assert decode_discovery_report(artifact) == report
    assert decode_discovery_report(artifact.encode("utf-8")) == report
    assert artifact == encode_discovery_report(decode_discovery_report(artifact))
    payload = json.loads(artifact)
    assert list(payload) == sorted(payload)
    assert payload["proposals"][0]["pair_id"].startswith("auto-")


def test_discovery_report_rejects_noncanonical_and_tampered_payloads() -> None:
    artifact = encode_discovery_report(discovery_report())
    payload = json.loads(artifact)
    payload["proposals"][0]["pair_id"] = "auto-" + "0" * 64
    tampered = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    with pytest.raises(DiscoveryReportInvalidError):
        decode_discovery_report(tampered)
    payload = json.loads(artifact)
    payload["saved_count"] = len(payload["proposals"]) + 1
    noncanonical = json.dumps(payload, ensure_ascii=False, sort_keys=False, indent=2)
    with pytest.raises(DiscoveryReportInvalidError):
        decode_discovery_report(noncanonical)


def test_schema3_round_trip_keeps_write_fields_and_projected_guards() -> None:
    plan = full_plan()
    pair = replace(
        plan.pairs[0],
        audio_guards=(
            AudioGuard(
                fact=fact("phone", "/storage/emulated/0/Music/A.flac"),
                track_id=TrackId("track-a"),
                projected=True,
            ),
        ),
    )
    plan = replace(
        plan,
        pairs=(pair,),
        schema_version=3,
        algorithm_version=3,
    )
    artifact = encode_plan(plan)
    decoded = decode_plan(artifact)
    assert decoded == plan
    assert decoded.writes[0].kind is plan.writes[0].kind
    assert decoded.pairs[0].audio_guards[0].projected is True
