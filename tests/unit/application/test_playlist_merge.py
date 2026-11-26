"""Pure master/peer merge, duplicate semantics and sealed DTO tests."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from typing import cast
from uuid import uuid4

import pytest

from factories.paths import make_location
from syncope.application.playlists.merge import (
    DedupeCandidate,
    MergeTranslationError,
    dedupe_occurrences,
    merge_master,
    merge_peer,
)
from syncope.application.playlists.sync_models import (
    AudioGuard,
    DuplicateMode,
    DuplicateOccurrence,
    FrozenPairPlan,
    FrozenPlaylistPlan,
    InvalidPlaylistSyncPlanError,
    Issue,
    PairMode,
    PlaylistPublishRejected,
    PlaylistPublishUncertain,
    PlaylistReplaceRequest,
    PlaylistWrite,
    TrackOccurrence,
)
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.sync.models import FileEvidence
from syncope.domain.tracks.models import TrackId

CREATED = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def occurrence(
    device: str, path: str, line: int, *, track_id: str | None = None, extinf: str | None = None
) -> TrackOccurrence:
    return TrackOccurrence(
        location=make_location(device, path),
        track_id=TrackId(track_id or f"track-{device}-{line}"),
        line=line,
        extinf=extinf,
    )


def fact(device: str, path: str, payload: bytes = b"audio") -> FileEvidence:
    return FileEvidence(
        location=make_location(device, path),
        size=len(payload),
        modified_at=CREATED,
        sha256=hashlib.sha256(payload).hexdigest(),
    )


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_write(
    *,
    pair_id: str = "pair-1",
    target: FileEvidence | None = None,
    output: str = "#EXTM3U\nC:\\Music\\a.flac\n",
) -> PlaylistWrite:
    return PlaylistWrite(
        pair_id=pair_id,
        target=target or fact("pc", r"C:\Music\Lists\Mix.m3u8"),
        output_utf8=output,
        output_sha256=digest(output),
        entries_before=1,
        entries_after=1,
        merge_removed=0,
        duplicates_removed=0,
    )


def make_pair(
    *,
    pair_id: str = "pair-1",
    mode: PairMode = "bidirectional",
    leader_device_id: DeviceId | None = None,
    left: FileEvidence | None = None,
    right: FileEvidence | None = None,
    left_duplicates: DuplicateMode = "off",
    right_duplicates: DuplicateMode = "off",
    audio_guards: Sequence[AudioGuard] = (),
    issues: Sequence[Issue] = (),
    duplicates: Sequence[DuplicateOccurrence] = (),
) -> FrozenPairPlan:
    return FrozenPairPlan(
        pair_id=pair_id,
        mode=mode,
        leader_device_id=leader_device_id,
        left=left if left is not None else fact("pc", r"C:\Music\Lists\Mix.m3u8"),
        right=right if right is not None else fact("phone", "/storage/emulated/0/Music/Mix.m3u8"),
        left_duplicates=left_duplicates,
        right_duplicates=right_duplicates,
        audio_guards=tuple(audio_guards),
        issues=tuple(issues),
        duplicates=tuple(duplicates),
    )


def make_plan(
    *,
    plan_id: str | None = None,
    created_at: datetime = CREATED,
    left_device_id: DeviceId | None = None,
    right_device_id: DeviceId | None = None,
    requested_pair_id: str | None = None,
    config_fingerprint: str | None = None,
    pairs: Sequence[FrozenPairPlan] | None = None,
    writes: Sequence[PlaylistWrite] = (),
) -> FrozenPlaylistPlan:
    return FrozenPlaylistPlan(
        plan_id=plan_id if plan_id is not None else uuid4().hex,
        created_at=created_at,
        left_device_id=left_device_id if left_device_id is not None else DeviceId("pc"),
        right_device_id=right_device_id if right_device_id is not None else DeviceId("phone"),
        requested_pair_id=requested_pair_id,
        config_fingerprint=config_fingerprint if config_fingerprint is not None else digest("config"),
        pairs=tuple(pairs) if pairs is not None else (make_pair(),),
        writes=tuple(writes),
    )


# ------------------------------------------------------------------ merge master


def test_merge_master_mirrors_order_repeats_and_removals() -> None:
    leader = (
        occurrence("pc", r"C:\Music\A.flac", 1),
        occurrence("pc", r"C:\Music\B.flac", 2),
        occurrence("pc", r"C:\Music\A.flac", 3),
    )
    f_a = occurrence("phone", "/storage/emulated/0/Music/A.flac", 10)
    f_b = occurrence("phone", "/storage/emulated/0/Music/B.flac", 11)
    merged = merge_master(leader, {1: f_a, 2: f_b, 3: f_a})
    assert merged == (f_a, f_b, f_a)


def test_merge_master_from_empty_leader_empties_follower() -> None:
    assert merge_master((), {}) == ()


def test_merge_master_requires_every_translation() -> None:
    leader = (occurrence("pc", r"C:\Music\A.flac", 1),)
    with pytest.raises(MergeTranslationError):
        merge_master(leader, {})


def test_merge_master_rejects_duplicate_source_lines() -> None:
    leader = (
        occurrence("pc", r"C:\Music\A.flac", 1),
        occurrence("pc", r"C:\Music\B.flac", 1),
    )
    with pytest.raises(InvalidPlaylistSyncPlanError):
        merge_master(leader, {})


# -------------------------------------------------------------------- merge peer


def test_merge_peer_uses_max_count_and_appends_in_opposite_order() -> None:
    left = (
        occurrence("pc", r"C:\Music\A.flac", 1, track_id="a1"),
        occurrence("pc", r"C:\Music\A.flac", 2, track_id="a2"),
        occurrence("pc", r"C:\Music\B.flac", 3, track_id="b"),
    )
    right = (
        occurrence("phone", "/storage/emulated/0/Music/B.flac", 10, track_id="b"),
        occurrence("phone", "/storage/emulated/0/Music/C.flac", 11, track_id="c1"),
        occurrence("phone", "/storage/emulated/0/Music/C.flac", 12, track_id="c2"),
        occurrence("phone", "/storage/emulated/0/Music/C.flac", 13, track_id="c3"),
    )
    translated_c1 = occurrence("pc", r"C:\Music\C.flac", 20, track_id="c1")
    translated_c2 = occurrence("pc", r"C:\Music\C.flac", 21, track_id="c2")
    translated_c3 = occurrence("pc", r"C:\Music\C.flac", 22, track_id="c3")
    translated_a1 = occurrence("phone", "/storage/emulated/0/Music/A.flac", 30, track_id="a1")
    translated_a2 = occurrence("phone", "/storage/emulated/0/Music/A.flac", 31, track_id="a2")
    merged_left, merged_right = merge_peer(
        left,
        right,
        left_identities=("a", "a", "b"),
        right_identities=("b", "c", "c", "c"),
        left_translation={11: translated_c1, 12: translated_c2, 13: translated_c3},
        right_translation={1: translated_a1, 2: translated_a2},
    )
    assert merged_left == (*left, translated_c1, translated_c2, translated_c3)
    assert merged_right == (*right, translated_a1, translated_a2)


def test_merge_peer_does_not_reorder_equal_counts() -> None:
    left = (
        occurrence("pc", r"C:\Music\A.flac", 1),
        occurrence("pc", r"C:\Music\B.flac", 2),
    )
    right = (
        occurrence("phone", "/storage/emulated/0/Music/B.flac", 10),
        occurrence("phone", "/storage/emulated/0/Music/A.flac", 11),
    )
    merged_left, merged_right = merge_peer(
        left,
        right,
        left_identities=("a", "b"),
        right_identities=("b", "a"),
        left_translation={},
        right_translation={},
    )
    assert merged_left == left
    assert merged_right == right


def test_merge_peer_asymmetric_remove_is_re_added_and_can_be_re_removed() -> None:
    left = (
        occurrence("pc", r"C:\Music\A.flac", 1),
        occurrence("pc", r"C:\Music\B.flac", 2),
    )
    right = (
        occurrence("phone", "/storage/emulated/0/Music/A.flac", 10),
        occurrence("phone", "/storage/emulated/0/Music/B.flac", 11),
        occurrence("phone", "/storage/emulated/0/Music/B.flac", 12),
    )
    translated_b = occurrence("pc", r"C:\Music\B.flac", 20)
    merged_left, _ = merge_peer(
        left,
        right,
        left_identities=("a", "b"),
        right_identities=("a", "b", "b"),
        left_translation={12: translated_b},
        right_translation={},
    )
    assert merged_left == (*left, translated_b)

    deduped = dedupe_occurrences(
        (
            DedupeCandidate(merged_left[0], path_key=r"c:\music\a.flac", size=10, sha256=None),
            DedupeCandidate(merged_left[1], path_key=r"c:\music\b.flac", size=10, sha256=None),
            DedupeCandidate(merged_left[2], path_key=r"c:\music\b.flac", size=10, sha256=None),
        ),
        mode="remove",
    )
    assert deduped.occurrences == left
    assert [record.removed for record in deduped.duplicates] == [True]


def test_merge_peer_rejects_missing_translation_and_same_device() -> None:
    left = (occurrence("pc", r"C:\Music\A.flac", 1),)
    right = (
        occurrence("phone", "/storage/emulated/0/Music/A.flac", 10),
        occurrence("phone", "/storage/emulated/0/Music/B.flac", 11),
    )
    with pytest.raises(MergeTranslationError):
        merge_peer(
            left,
            right,
            left_identities=("a",),
            right_identities=("a", "b"),
            left_translation={},
            right_translation={},
        )
    with pytest.raises(InvalidPlaylistSyncPlanError):
        merge_peer(
            (occurrence("pc", r"C:\Music\A.flac", 1),),
            (occurrence("pc", r"C:\Music\B.flac", 2),),
            left_identities=("a",),
            right_identities=("b",),
            left_translation={},
            right_translation={},
        )


def test_merge_peer_rejects_misaligned_identities() -> None:
    with pytest.raises(InvalidPlaylistSyncPlanError):
        merge_peer(
            (occurrence("pc", r"C:\Music\A.flac", 1),),
            (occurrence("phone", "/storage/emulated/0/Music/A.flac", 2),),
            left_identities=(),
            right_identities=("a",),
            left_translation={},
            right_translation={},
        )


# ----------------------------------------------------------------------- dedupe


def candidate(
    device: str,
    path: str,
    line: int,
    *,
    path_key: str,
    size: int = 10,
    sha256: str | None = None,
) -> DedupeCandidate:
    return DedupeCandidate(
        occurrence=occurrence(device, path, line),
        path_key=path_key,
        size=size,
        sha256=sha256,
    )


def test_dedupe_off_ignores_identical_evidence() -> None:
    items = (
        candidate("pc", r"C:\Music\A.flac", 1, path_key="a", sha256=digest("same")),
        candidate("pc", r"C:\Music\A.flac", 2, path_key="a", sha256=digest("same")),
    )
    result = dedupe_occurrences(items, mode="off")
    assert result.occurrences == tuple(item.occurrence for item in items)
    assert result.duplicates == ()


def test_dedupe_report_keeps_all_and_links_same_path() -> None:
    items = (
        candidate("pc", r"C:\Music\A.flac", 1, path_key="a"),
        candidate("pc", r"C:\Music\B.flac", 2, path_key="b"),
        candidate("pc", r"C:\Music\A.flac", 3, path_key="a"),
    )
    result = dedupe_occurrences(items, mode="report")
    assert len(result.occurrences) == 3
    assert result.duplicates == (
        DuplicateOccurrence(kept_position=0, duplicate_position=2, evidence="same_path", removed=False),
    )


def test_dedupe_remove_keeps_first_occurrence() -> None:
    items = (
        candidate("pc", r"C:\Music\A.flac", 1, path_key="a"),
        candidate("pc", r"C:\Music\B.flac", 2, path_key="b"),
        candidate("pc", r"C:\Music\A.flac", 3, path_key="a"),
    )
    result = dedupe_occurrences(items, mode="remove")
    assert result.occurrences == (items[0].occurrence, items[1].occurrence)
    assert result.duplicates == (
        DuplicateOccurrence(kept_position=0, duplicate_position=2, evidence="same_path", removed=True),
    )


def test_dedupe_links_equal_size_and_digest_across_paths() -> None:
    items = (
        candidate("pc", r"C:\Music\A.flac", 1, path_key="a", size=10, sha256=digest("same")),
        candidate("pc", r"C:\Music\B.flac", 2, path_key="b", size=10, sha256=digest("same")),
    )
    result = dedupe_occurrences(items, mode="remove")
    assert result.occurrences == (items[0].occurrence,)
    assert result.duplicates == (
        DuplicateOccurrence(kept_position=0, duplicate_position=1, evidence="full_sha256", removed=True),
    )


def test_dedupe_never_guesses_from_size_or_absent_digest() -> None:
    items = (
        candidate("pc", r"C:\Music\A.flac", 1, path_key="a", size=10, sha256=None),
        candidate("pc", r"C:\Music\B.flac", 2, path_key="b", size=10, sha256=None),
        candidate("pc", r"C:\Music\C.flac", 3, path_key="c", size=11, sha256=digest("same")),
        candidate("pc", r"C:\Music\D.flac", 4, path_key="d", size=10, sha256=digest("same")),
    )
    result = dedupe_occurrences(items, mode="report")
    assert result.duplicates == ()
    assert len(result.occurrences) == 4


def test_dedupe_groups_transitively_and_marks_later_occurrences() -> None:
    shared = digest("shared")
    items = (
        candidate("pc", r"C:\Music\A.flac", 1, path_key="a", size=10, sha256=shared),
        candidate("pc", r"C:\Music\A.flac", 2, path_key="a", size=10, sha256=None),
        candidate("pc", r"C:\Music\B.flac", 3, path_key="b", size=10, sha256=shared),
    )
    result = dedupe_occurrences(items, mode="remove")
    assert result.occurrences == (items[0].occurrence,)
    assert [duplicate.duplicate_position for duplicate in result.duplicates] == [1, 2]
    assert [duplicate.evidence for duplicate in result.duplicates] == ["same_path", "full_sha256"]


def test_dedupe_rejects_unknown_mode_and_bad_candidates() -> None:
    with pytest.raises(InvalidPlaylistSyncPlanError):
        dedupe_occurrences((), mode=cast(DuplicateMode, "silent"))
    with pytest.raises(InvalidPlaylistSyncPlanError):
        DedupeCandidate(occurrence=occurrence("pc", r"C:\Music\A.flac", 1), path_key="", size=1, sha256=None)
    with pytest.raises(InvalidPlaylistSyncPlanError):
        DedupeCandidate(occurrence=occurrence("pc", r"C:\Music\A.flac", 1), path_key="a", size=1, sha256="ABC")


# --------------------------------------------------------------- frozen DTOs


def test_dtos_are_frozen_and_normalize_sequences() -> None:
    occurrence_row = occurrence("pc", r"C:\Music\A.flac", 1)
    with pytest.raises(FrozenInstanceError):
        occurrence_row.__setattr__("line", 2)

    pair = make_pair(audio_guards=[], issues=[], duplicates=[])
    plan = make_plan(pairs=[pair], writes=[make_write()])
    assert isinstance(plan.pairs, tuple)
    assert isinstance(pair.audio_guards, tuple)
    assert isinstance(plan.writes, tuple)
    with pytest.raises(FrozenInstanceError):
        plan.__setattr__("plan_id", uuid4().hex)


def test_track_occurrence_requires_valid_shape() -> None:
    with pytest.raises(InvalidPlaylistSyncPlanError):
        TrackOccurrence(location=make_location("pc", r"C:\Music\A.flac"), track_id=TrackId("t"), line=0)
    with pytest.raises(InvalidPlaylistSyncPlanError):
        TrackOccurrence(
            location=make_location("pc", r"C:\Music\A.flac"),
            track_id=TrackId("t"),
            line=1,
            extinf="#EXTINF:1\n",
        )
    with pytest.raises(InvalidPlaylistSyncPlanError):
        TrackOccurrence(
            location=make_location("pc", r"C:\Music\A.flac"),
            track_id=TrackId("t"),
            line=1,
            extinf="#comment",
        )


def test_duplicate_occurrence_requires_later_position_and_boolean_removed() -> None:
    with pytest.raises(InvalidPlaylistSyncPlanError):
        DuplicateOccurrence(kept_position=2, duplicate_position=2, evidence="same_path", removed=True)
    with pytest.raises(InvalidPlaylistSyncPlanError):
        DuplicateOccurrence(kept_position=0, duplicate_position=1, evidence="same_path", removed=cast(bool, 1))


def test_issue_requires_whitelisted_code_and_typed_flags() -> None:
    Issue("playlist_missing", DeviceId("pc"), 1, True)
    with pytest.raises(InvalidPlaylistSyncPlanError):
        Issue("unknown_code", None, None, True)
    with pytest.raises(InvalidPlaylistSyncPlanError):
        Issue("playlist_missing", None, None, cast(bool, 1))


def test_plan_rejects_invalid_ids_digests_and_devices() -> None:
    with pytest.raises(InvalidPlaylistSyncPlanError):
        make_plan(plan_id=uuid4().hex.upper())
    with pytest.raises(InvalidPlaylistSyncPlanError):
        make_plan(plan_id="not-a-plan")
    with pytest.raises(InvalidPlaylistSyncPlanError):
        make_plan(config_fingerprint="ABC")
    with pytest.raises(InvalidPlaylistSyncPlanError):
        make_plan(left_device_id=DeviceId("phone"))
    with pytest.raises(InvalidPlaylistSyncPlanError):
        make_plan(created_at=cast(datetime, datetime(2026, 1, 1)))


def test_plan_rejects_duplicate_pairs_and_absent_requested_pair() -> None:
    with pytest.raises(InvalidPlaylistSyncPlanError):
        make_plan(pairs=(make_pair(), make_pair()))
    with pytest.raises(InvalidPlaylistSyncPlanError):
        make_plan(requested_pair_id="other")


def test_plan_rejects_write_shape_and_relationship_violations() -> None:
    pair = make_pair()
    with pytest.raises(InvalidPlaylistSyncPlanError):
        make_plan(pairs=(pair,), writes=(make_write(pair_id="missing"),))
    with pytest.raises(InvalidPlaylistSyncPlanError):
        make_plan(pairs=(pair,), writes=(make_write(), make_write()))
    with pytest.raises(InvalidPlaylistSyncPlanError):
        make_plan(
            pairs=(make_pair(issues=(Issue("playlist_missing", None, None, True),)),),
            writes=(make_write(),),
        )
    other_target = fact("pc", r"C:\Music\Other.m3u8")
    with pytest.raises(InvalidPlaylistSyncPlanError):
        make_plan(pairs=(pair,), writes=(make_write(target=other_target),))


def test_pair_requires_master_leader_consistency() -> None:
    with pytest.raises(InvalidPlaylistSyncPlanError):
        make_pair(mode="master", leader_device_id=None)
    with pytest.raises(InvalidPlaylistSyncPlanError):
        make_pair(mode="bidirectional", leader_device_id=DeviceId("pc"))
    make_pair(mode="master", leader_device_id=DeviceId("pc"))


def test_write_rejects_bad_counters_and_digest() -> None:
    with pytest.raises(InvalidPlaylistSyncPlanError):
        PlaylistWrite(
            pair_id="pair-1",
            target=fact("pc", r"C:\Music\Lists\Mix.m3u8"),
            output_utf8="#EXTM3U\n",
            output_sha256=digest("#EXTM3U\n"),
            entries_before=cast(int, True),
            entries_after=0,
            merge_removed=0,
            duplicates_removed=0,
        )
    with pytest.raises(InvalidPlaylistSyncPlanError):
        PlaylistWrite(
            pair_id="pair-1",
            target=fact("pc", r"C:\Music\Lists\Mix.m3u8"),
            output_utf8="#EXTM3U\n",
            output_sha256=digest("#EXTM3U\nx"),
            entries_before=0,
            entries_after=0,
            merge_removed=0,
            duplicates_removed=0,
        )


def test_replacement_request_validates_bytes_and_digest() -> None:
    output = b"#EXTM3U\n"
    request = PlaylistReplaceRequest(
        location=make_location("pc", r"C:\Music\Lists\Mix.m3u8"),
        expected=FilePrecondition(size=10, modified_at=CREATED),
        original_sha256=digest("original"),
        output=output,
        output_sha256=hashlib.sha256(output).hexdigest(),
    )
    assert request.output == output
    with pytest.raises(InvalidPlaylistSyncPlanError):
        PlaylistReplaceRequest(
            location=make_location("pc", r"C:\Music\Lists\Mix.m3u8"),
            expected=FilePrecondition(size=10, modified_at=CREATED),
            original_sha256=digest("original"),
            output=output,
            output_sha256=digest("different"),
        )
    with pytest.raises(InvalidPlaylistSyncPlanError):
        PlaylistReplaceRequest(
            location=make_location("pc", r"C:\Music\Lists\Mix.m3u8"),
            expected=FilePrecondition(size=10, modified_at=CREATED),
            original_sha256=digest("original"),
            output=b"",
            output_sha256=hashlib.sha256(b"").hexdigest(),
        )


def test_typed_publish_errors_are_playlist_sync_errors() -> None:
    with pytest.raises(PlaylistPublishRejected):
        raise PlaylistPublishRejected("no replacement")
    with pytest.raises(PlaylistPublishUncertain):
        raise PlaylistPublishUncertain("possibly replaced")


def test_audio_guard_requires_evidence_and_track_id() -> None:
    AudioGuard(fact=fact("pc", r"C:\Music\A.flac"), track_id=TrackId("t"))
    with pytest.raises(InvalidPlaylistSyncPlanError):
        AudioGuard(fact=fact("pc", r"C:\Music\A.flac"), track_id=cast(TrackId, "t"))
