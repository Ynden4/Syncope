"""Canonical codec contracts of sealed full-sync artifacts."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from syncope.application.deletion.models import DeletionTarget, PlaylistGuard
from syncope.application.full_sync.codec import decode_deletion_plan, encode_deletion_plan
from syncope.application.full_sync.errors import FullSyncPlanError
from syncope.application.full_sync.models import (
    FullSyncDeletionPlan,
    FullSyncUnlink,
    FullSyncWarning,
    PlaylistDeletion,
    PreservedReason,
    PreservedTrack,
    WarningSeverity,
)
from syncope.config.models import ScopePolicy
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.sync.models import SyncTopology
from syncope.domain.tracks.models import TrackId

NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
DIGEST = "a" * 64


def _target(device: str, path: str, *, digest: str | None = DIGEST) -> DeletionTarget:
    return DeletionTarget(
        location=DeviceLocation(DeviceId(device), path),
        expected=FilePrecondition(size=10, modified_at=NOW),
        sha256=digest,
    )


def _plan() -> FullSyncDeletionPlan:
    return FullSyncDeletionPlan(
        topology=SyncTopology.MASTER_PC,
        scope_policy=ScopePolicy.DEVICE,
        unlinks=(
            FullSyncUnlink(
                track_id=TrackId("track-1"),
                target=_target("phone", "/storage/emulated/0/Music/a.mp3"),
            ),
        ),
        playlist_purges=(
            PlaylistGuard(
                original=_target("phone", "/storage/emulated/0/Music/Mix.m3u8"),
                output=b"#EXTM3U\n",
                removed_lines=(2,),
            ),
        ),
        catalog_delete_track_ids=(TrackId("track-1"),),
        preserved_tracks=(PreservedTrack(track_id=TrackId("track-2"), reason=PreservedReason.OUTSIDE_PAIR),),
        warnings=(
            FullSyncWarning(
                code="outside_pair_copy_preserved",
                severity=WarningSeverity.PARTIAL,
                message="preserved",
                track_id=TrackId("track-2"),
                device_id=DeviceId("tablet"),
                path="/music/x.mp3",
            ),
        ),
        config_fingerprint="b" * 64,
    )


def test_deletion_plan_roundtrip_is_exact() -> None:
    plan = _plan()
    artifact = encode_deletion_plan(plan)
    assert decode_deletion_plan(artifact) == plan


def test_deletion_plan_rejects_non_canonical_text() -> None:
    artifact = encode_deletion_plan(_plan())
    with pytest.raises(FullSyncPlanError):
        decode_deletion_plan(" " + artifact)


def test_deletion_plan_rejects_unknown_and_duplicate_keys() -> None:
    artifact = encode_deletion_plan(_plan())
    payload = json.loads(artifact)
    payload["extra"] = 1
    with pytest.raises(FullSyncPlanError):
        decode_deletion_plan(json.dumps(payload))
    duplicated = artifact[:-1] + ',"schema_version":1}'
    with pytest.raises(FullSyncPlanError):
        decode_deletion_plan(duplicated)


def test_deletion_plan_rejects_tampered_payload() -> None:
    artifact = encode_deletion_plan(_plan())
    payload = json.loads(artifact)
    payload["catalog_delete_track_ids"] = ["track-9"]
    with pytest.raises(FullSyncPlanError):
        decode_deletion_plan(json.dumps(payload))


def test_deletion_plan_v2_roundtrips_playlist_deletes() -> None:
    plan = replace(
        _plan(),
        playlist_deletes=(
            PlaylistDeletion(
                pair_id="pair-1",
                manual=True,
                target=_target("phone", "/storage/emulated/0/Music/Playlists/Mix.m3u8"),
                expected_pair_digest="c" * 64,
            ),
            PlaylistDeletion(
                pair_id="pair-2",
                manual=False,
                target=DeletionTarget(
                    location=DeviceLocation(DeviceId("phone"), "/storage/emulated/0/Music/Playlists/Gone.m3u8"),
                    expected=None,
                    sha256=None,
                ),
                expected_pair_digest="d" * 64,
                cleanup_only=True,
            ),
        ),
    )
    artifact = encode_deletion_plan(plan)
    assert '"playlist_deletes"' in artifact
    decoded = decode_deletion_plan(artifact)
    assert decoded == plan
    assert decoded.schema_version == 2


def test_deletion_plan_v1_reencodes_without_playlist_deletes() -> None:
    plan = replace(_plan(), schema_version=1)
    artifact = encode_deletion_plan(plan)
    assert '"playlist_deletes"' not in artifact
    decoded = decode_deletion_plan(artifact)
    assert decoded == plan
    assert encode_deletion_plan(decoded) == artifact


def test_deletion_plan_v1_rejects_playlist_deletes_key() -> None:
    for payload in (
        {**json.loads(encode_deletion_plan(replace(_plan(), schema_version=1))), "playlist_deletes": []},
        json.loads(encode_deletion_plan(_plan())) | {"schema_version": 1},
    ):
        with pytest.raises(FullSyncPlanError):
            decode_deletion_plan(json.dumps(payload))


def test_schema_v1_deletion_plan_rejects_playlist_deletes() -> None:
    with pytest.raises(ValueError):
        replace(
            _plan(),
            schema_version=1,
            playlist_deletes=(
                PlaylistDeletion(
                    pair_id="pair-1",
                    manual=True,
                    target=_target("phone", "/storage/emulated/0/Music/Playlists/Mix.m3u8"),
                    expected_pair_digest="c" * 64,
                ),
            ),
        )


def test_deletion_plan_rejects_bidirectional_playlist_deletes() -> None:
    with pytest.raises(ValueError):
        replace(
            replace(_plan(), unlinks=(), playlist_purges=(), catalog_delete_track_ids=()),
            topology=SyncTopology.BIDIRECTIONAL,
            playlist_deletes=(
                PlaylistDeletion(
                    pair_id="pair-1",
                    manual=True,
                    target=_target("phone", "/storage/emulated/0/Music/Playlists/Mix.m3u8"),
                    expected_pair_digest="c" * 64,
                ),
            ),
        )


def test_deletion_plan_model_rejects_overlapping_targets() -> None:
    plan = _plan()
    with pytest.raises(ValueError):
        replace(
            plan,
            unlinks=tuple(plan.unlinks) * 2,
        )
