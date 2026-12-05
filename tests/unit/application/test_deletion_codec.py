"""Canonical deletion artifact codec and model validation."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime

import pytest

from factories.paths import make_location
from syncope.application.deletion.codec import (
    compute_deletion_digest,
    decode_deletion,
    encode_deletion,
)
from syncope.application.deletion.errors import DeletionArtifactError
from syncope.application.deletion.models import (
    DeletionArtifact,
    DeletionTarget,
    PlaylistGuard,
)
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.tracks.models import TrackId

_NOW = datetime(2026, 1, 1, 12, 0, 0, 123456, tzinfo=UTC)
_FP = "a" * 64
_PLAN = "b" * 32
_SHA = "c" * 64


def _facts(size: int = 10) -> FilePrecondition:
    return FilePrecondition(size=size, modified_at=_NOW)


def _target(location: DeviceLocation, *, expected: FilePrecondition | None = None, digest: str | None = None):
    return DeletionTarget(location=location, expected=expected, sha256=digest)


def _omni() -> DeletionArtifact:
    pc = make_location("pc", r"C:\Music\Artist\song.mp3")
    phone = make_location("phone", "/storage/emulated/0/Music/Artist/song.mp3")
    mix = make_location("pc", r"C:\Music\Mix\mix.m3u8")
    unlinks = tuple(
        sorted(
            (
                _target(pc, expected=_facts(), digest=_SHA),
                _target(phone, expected=None),
            ),
            key=lambda item: (item.location.device_id.value, item.path_key),
        )
    )
    guard = PlaylistGuard(
        original=_target(mix, expected=_facts(100), digest=_SHA),
        output=b"#EXTM3U\n",
        removed_lines=(2,),
    )
    return DeletionArtifact(
        plan_id=_PLAN,
        mode="omni_track",
        selected_id="seed",
        device_fingerprint=_FP,
        matching_fingerprint=_FP,
        deletion_fingerprint=_FP,
        matches=(("seed", "copy"),),
        owners=(
            (TrackId("copy"), (phone,)),
            (TrackId("seed"), (pc, phone)),
        ),
        unlinks=unlinks,
        playlists=(guard,),
        warnings=("catalog_only", "m3u8_purge_disabled"),
    )


def test_canonical_round_trip() -> None:
    artifact = _omni()
    encoded = encode_deletion(artifact)
    assert decode_deletion(encoded) == artifact
    assert decode_deletion(encoded.encode("utf-8")) == artifact
    assert encode_deletion(decode_deletion(encoded)) == encoded
    assert compute_deletion_digest(artifact) == __import__("hashlib").sha256(encoded.encode()).hexdigest()
    payload = json.loads(encoded)
    assert set(payload) == {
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
    assert payload["schema_version"] == 1
    assert payload["playlists"][0]["output"] == base64.b64encode(b"#EXTM3U\n").decode()
    assert payload["unlinks"][0]["expected"]["modified_at"] == "2026-01-01T12:00:00.123456Z"


def test_track_device_requires_one_owner_and_one_unlink() -> None:
    external = make_location("pc", r"D:\External\song.mp3")
    managed = make_location("pc", r"C:\Music\Artist\song.mp3")
    artifact = DeletionArtifact(
        plan_id=_PLAN,
        mode="track_device",
        selected_id="track",
        device_fingerprint=_FP,
        matching_fingerprint=None,
        deletion_fingerprint=_FP,
        matches=(),
        owners=((TrackId("track"), (external, managed)),),
        unlinks=(_target(managed, expected=None),),
        playlists=(),
        warnings=("catalog_unchanged", "unmanaged_locations_kept"),
    )
    assert decode_deletion(encode_deletion(artifact)) == artifact
    assert [step.kind for step in artifact.steps()] == ["unlink"]
    assert artifact.track_ids == ("track",)


def test_playlist_device_has_only_one_unlink() -> None:
    location = make_location("pc", r"C:\Music\Mix\mix.m3u8")
    artifact = DeletionArtifact(
        plan_id=_PLAN,
        mode="playlist_device",
        selected_id="playlist",
        device_fingerprint=_FP,
        matching_fingerprint=None,
        deletion_fingerprint=_FP,
        matches=(),
        owners=(),
        unlinks=(_target(location, expected=_facts()),),
        playlists=(),
        warnings=("pair_unchanged",),
    )
    assert decode_deletion(encode_deletion(artifact)) == artifact
    assert [step.kind for step in artifact.steps()] == ["unlink"]


def test_step_order_and_evidence_only_guards() -> None:
    artifact = _omni()
    evidence_only = PlaylistGuard(
        original=_target(make_location("pc", r"C:\Music\Mix\other.m3u8"), expected=_facts(50), digest=_SHA),
        output=None,
        removed_lines=(),
    )
    pc = make_location("pc", r"C:\Music\Artist\song.mp3")
    phone = make_location("phone", "/storage/emulated/0/Music/Artist/song.mp3")
    artifact = DeletionArtifact(
        plan_id=artifact.plan_id,
        mode="omni_track",
        selected_id=artifact.selected_id,
        device_fingerprint=_FP,
        matching_fingerprint=_FP,
        deletion_fingerprint=_FP,
        matches=artifact.matches,
        owners=((TrackId("seed"), (pc, phone)),),
        unlinks=artifact.unlinks,
        playlists=(evidence_only, *artifact.playlists),
        warnings=(),
    )
    assert [step.kind for step in artifact.steps()] == ["rewrite_m3u8", "unlink", "unlink", "delete_catalog"]
    assert [step.index for step in artifact.steps()] == [0, 1, 2, 3]
    assert artifact.steps()[0].removed_lines == (2,)


def test_expected_absence_is_allowed_for_unlink() -> None:
    absent = make_location("pc", r"C:\Music\Gone\song.mp3")
    artifact = DeletionArtifact(
        plan_id=_PLAN,
        mode="track_device",
        selected_id="track",
        device_fingerprint=_FP,
        matching_fingerprint=None,
        deletion_fingerprint=_FP,
        matches=(),
        owners=((TrackId("track"), (absent,)),),
        unlinks=(_target(absent, expected=None),),
        playlists=(),
        warnings=(),
    )
    assert decode_deletion(encode_deletion(artifact)).unlinks[0].expected is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value + b" ",
        lambda value: value.replace(b'"schema_version":1', b'"schema_version": 1'),
        lambda value: value.replace(b'"selected_id":"seed"', b'"selected_id":"other"'),
    ],
)
def test_tampered_or_noncanonical_payload_is_rejected(mutate) -> None:
    encoded = encode_deletion(_omni()).encode()
    with pytest.raises(DeletionArtifactError):
        decode_deletion(mutate(encoded))


def test_noncanonical_warning_order_is_rejected() -> None:
    payload = json.loads(encode_deletion(_omni()))
    payload["warnings"] = list(reversed(payload["warnings"]))
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    with pytest.raises(DeletionArtifactError):
        decode_deletion(text)


def test_unknown_missing_and_duplicate_keys_are_rejected() -> None:
    payload = json.loads(encode_deletion(_omni()))
    payload["extra"] = 1
    with pytest.raises(DeletionArtifactError):
        decode_deletion(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    payload = json.loads(encode_deletion(_omni()))
    del payload["selected_id"]
    with pytest.raises(DeletionArtifactError):
        decode_deletion(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    encoded = encode_deletion(_omni()).replace('"warnings":', '"warnings":[],"warnings":', 1)
    with pytest.raises(DeletionArtifactError):
        decode_deletion(encoded)


def test_invalid_digest_and_hash_without_facts_are_rejected() -> None:
    with pytest.raises(ValueError):
        DeletionTarget(location=make_location(), expected=None, sha256=_SHA)
    with pytest.raises(ValueError):
        DeletionTarget(location=make_location(), expected=_facts(), sha256="not-hex")
    payload = json.loads(encode_deletion(_omni()))
    payload["device_fingerprint"] = "A" * 64
    with pytest.raises(DeletionArtifactError):
        decode_deletion(json.dumps(payload, sort_keys=True, separators=(",", ":")))


def test_mode_specific_incomplete_content_is_rejected() -> None:
    phone = make_location("phone", "/storage/emulated/0/Music/Artist/song.mp3")
    with pytest.raises(ValueError):
        DeletionArtifact(
            plan_id=_PLAN,
            mode="omni_track",
            selected_id="seed",
            device_fingerprint=_FP,
            matching_fingerprint=_FP,
            deletion_fingerprint=_FP,
            matches=(),
            owners=((TrackId("other"), (phone,)),),
            unlinks=(),
            playlists=(),
            warnings=(),
        )
    with pytest.raises(ValueError):
        DeletionArtifact(
            plan_id=_PLAN,
            mode="track_device",
            selected_id="track",
            device_fingerprint=_FP,
            matching_fingerprint=None,
            deletion_fingerprint=_FP,
            matches=(),
            owners=(),
            unlinks=(),
            playlists=(),
            warnings=(),
        )


def test_duplicate_unlinks_are_rejected_and_unsorted_are_canonicalized() -> None:
    first = make_location("pc", r"C:\Music\A\a.mp3")
    second = make_location("pc", r"C:\Music\B\b.mp3")
    target_a = _target(first, expected=_facts())
    target_b = _target(second, expected=_facts())
    with pytest.raises(ValueError):
        DeletionArtifact(
            plan_id=_PLAN,
            mode="omni_track",
            selected_id="seed",
            device_fingerprint=_FP,
            matching_fingerprint=_FP,
            deletion_fingerprint=_FP,
            matches=(),
            owners=((TrackId("seed"), (first, second)),),
            unlinks=(target_a, target_a),
            playlists=(),
            warnings=(),
        )
    canonical = DeletionArtifact(
        plan_id=_PLAN,
        mode="omni_track",
        selected_id="seed",
        device_fingerprint=_FP,
        matching_fingerprint=_FP,
        deletion_fingerprint=_FP,
        matches=(),
        owners=((TrackId("seed"), (first, second)),),
        unlinks=(target_b, target_a),
        playlists=(),
        warnings=(),
    )
    assert [target.location for target in canonical.unlinks] == [first, second]


def test_playlist_guard_output_consistency() -> None:
    guard = _omni().playlists[0]
    with pytest.raises(ValueError):
        PlaylistGuard(original=guard.original, output=None, removed_lines=(2,))
    with pytest.raises(ValueError):
        PlaylistGuard(original=guard.original, output=b"#EXTM3U\n", removed_lines=())
    with pytest.raises(ValueError):
        PlaylistGuard(original=guard.original, output=b"x", removed_lines=(0,))


def test_closed_warning_set() -> None:
    location = make_location("pc", r"C:\Music\Mix\mix.m3u8")
    with pytest.raises(ValueError):
        DeletionArtifact(
            plan_id=_PLAN,
            mode="playlist_device",
            selected_id="playlist",
            device_fingerprint=_FP,
            matching_fingerprint=None,
            deletion_fingerprint=_FP,
            matches=(),
            owners=(),
            unlinks=(_target(location, expected=_facts()),),
            playlists=(),
            warnings=("invented_warning",),
        )


def test_wrong_matching_fingerprint_for_non_omni() -> None:
    location = make_location("pc", r"C:\Music\Mix\mix.m3u8")
    with pytest.raises(ValueError):
        DeletionArtifact(
            plan_id=_PLAN,
            mode="playlist_device",
            selected_id="playlist",
            device_fingerprint=_FP,
            matching_fingerprint=_FP,
            deletion_fingerprint=_FP,
            matches=(),
            owners=(),
            unlinks=(_target(location, expected=_facts()),),
            playlists=(),
            warnings=(),
        )


def test_bytes_limit_is_enforced() -> None:
    payload = encode_deletion(_omni())
    with pytest.raises(DeletionArtifactError):
        decode_deletion(b" " * (32 * 1024 * 1024 + 1))
    assert len(payload) < 32 * 1024 * 1024
