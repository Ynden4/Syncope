"""Pure playlist pair discovery scoring tests."""

from __future__ import annotations

from typing import cast

import pytest

from factories.paths import make_location
from syncope.application.playlists.sync.discovery import (
    FUZZY_THRESHOLD_BPS,
    PlaylistCandidate,
    content_score_bps,
    discovery_pair_id,
    name_score_bps,
    normalize_playlist_name,
    score_playlist_pairs,
)
from syncope.application.playlists.sync.errors import DiscoveryLimitError, InvalidDiscoveryInputError
from syncope.domain.devices.models import DeviceId


def candidate(
    name: str,
    *,
    device: str = "pc",
    filename: str | None = None,
    root: str | None = None,
    identities: frozenset[str] = frozenset(),
    complete: bool = False,
    reserved: bool = False,
    verified: bool = True,
) -> PlaylistCandidate:
    file_name = filename or name
    if device == "pc":
        raw = root or rf"C:\Music\Playlists\{file_name}.m3u8"
    else:
        raw = root or f"/storage/emulated/0/Music/Playlists/{file_name}.m3u8"
    return PlaylistCandidate(
        device_id=DeviceId(device),
        location=make_location(device, raw),
        name=name,
        identities=identities,
        complete=complete,
        reserved=reserved,
        verified=verified,
    )


def statuses(proposals: tuple) -> dict[tuple[str, str], str]:
    return {(proposal.left.name, proposal.right.name): proposal.status for proposal in proposals}


def test_normalize_playlist_name_folds_case_punctuation_and_unicode() -> None:
    assert normalize_playlist_name("  Road Trip!!  ") == "road trip"
    assert normalize_playlist_name("Road-Trip") == "road trip"
    assert normalize_playlist_name("ＲＯＡＤ　ＴＲＩＰ") == "road trip"  # noqa: RUF001
    assert normalize_playlist_name("---") == ""
    assert normalize_playlist_name("Café_Mix 2") == "café mix 2"


def test_name_score_bps_matches_road_trip_spelling() -> None:
    assert name_score_bps("Road Trip", "Road-Trip") == 10_000


def test_name_score_bps_accepts_a_typo_on_a_long_name() -> None:
    score = name_score_bps("Greatest Hits Collection", "Greatest Hits Collecton")
    assert score >= FUZZY_THRESHOLD_BPS
    assert score == 9_583


def test_name_score_bps_rejects_short_unequal_names_and_empty_names() -> None:
    assert name_score_bps("ab", "abc") == 0
    assert name_score_bps("", "anything") == 0
    assert name_score_bps("Mix A", "Mix B") < FUZZY_THRESHOLD_BPS


def test_content_score_requires_complete_lists_and_two_shared_identities() -> None:
    assert content_score_bps(frozenset({"a"}), frozenset({"a"}), left_complete=True, right_complete=True) == 0
    assert (
        content_score_bps(
            frozenset({"a", "b"}),
            frozenset({"a", "b", "c"}),
            left_complete=True,
            right_complete=True,
        )
        == 0
    )
    assert (
        content_score_bps(frozenset({"a", "b"}), frozenset({"a", "b"}), left_complete=False, right_complete=True) == 0
    )
    assert (
        content_score_bps(frozenset({"a", "b"}), frozenset({"a", "b"}), left_complete=True, right_complete=True)
        == 10_000
    )


def test_discovery_matches_road_trip_names() -> None:
    proposals = score_playlist_pairs((candidate("Road Trip"),), (candidate("Road-Trip", device="phone"),))
    assert len(proposals) == 1
    proposal = proposals[0]
    assert proposal.score_bps == 10_000
    assert proposal.matched_by == "name"
    assert proposal.status == "eligible"
    assert proposal.pair_id.startswith("auto-")


def test_discovery_marks_a_close_second_candidate_ambiguous() -> None:
    proposals = score_playlist_pairs(
        (candidate("Greatest Hits Collection"),),
        (
            candidate("Greatest Hits Collection", device="phone", filename="a"),
            candidate("Greatest Hits Collectio", device="phone", filename="b"),
        ),
    )
    assert statuses(proposals)[("Greatest Hits Collection", "Greatest Hits Collection")] == "ambiguous"
    assert all(proposal.status != "eligible" for proposal in proposals)


def test_discovery_accepts_a_margin_of_at_least_500_bps() -> None:
    proposals = score_playlist_pairs(
        (candidate("Greatest Hits Collection"),),
        (
            candidate("Greatest Hits Collection", device="phone", filename="a"),
            candidate("Greatest Hits Collect", device="phone", filename="b"),
        ),
    )
    assert statuses(proposals)[("Greatest Hits Collection", "Greatest Hits Collection")] == "eligible"
    assert statuses(proposals)[("Greatest Hits Collection", "Greatest Hits Collect")] == "ambiguous"


def test_discovery_ties_stay_ambiguous_regardless_of_order() -> None:
    left = (candidate("Road Trip"),)
    right = (
        candidate("Road Trip", device="phone", filename="a"),
        candidate("Road-Trip", device="phone", filename="b"),
    )
    forward = score_playlist_pairs(left, right)
    backward = score_playlist_pairs(left, tuple(reversed(right)))
    assert all(proposal.status == "ambiguous" for proposal in forward)
    assert forward == backward


def test_discovery_content_beats_unrelated_names_only_with_overlap() -> None:
    left = candidate("Alpha", identities=frozenset({"a", "b", "c", "d"}), complete=True)
    right = candidate(
        "Zeta",
        device="phone",
        identities=frozenset({"a", "b", "c", "d"}),
        complete=True,
    )
    proposals = score_playlist_pairs((left,), (right,))
    assert len(proposals) == 1
    assert proposals[0].matched_by == "content"
    assert proposals[0].score_bps == 10_000
    assert proposals[0].status == "eligible"


def test_discovery_content_does_not_beat_names_without_enough_overlap() -> None:
    left = candidate("Alpha", identities=frozenset({"a"}), complete=True)
    right = candidate("Zeta", device="phone", identities=frozenset({"a"}), complete=True)
    assert score_playlist_pairs((left,), (right,)) == ()


def test_discovery_skips_reserved_sides() -> None:
    left = candidate("Road Trip", reserved=True)
    right = candidate("Road-Trip", device="phone")
    assert score_playlist_pairs((left,), (right,)) == ()
    assert (
        score_playlist_pairs((candidate("Road Trip"),), (candidate("Road-Trip", device="phone", reserved=True),)) == ()
    )


def test_discovery_reports_unverified_candidates_as_not_savable() -> None:
    proposals = score_playlist_pairs(
        (candidate("Road Trip", verified=False),),
        (candidate("Road-Trip", device="phone"),),
    )
    assert len(proposals) == 1
    assert proposals[0].status == "unverified"


def test_discovery_sorting_and_ids_are_input_order_independent() -> None:
    left = (candidate("Road Trip"), candidate("Night Drive"))
    right = (candidate("Road-Trip", device="phone"), candidate("Night-Drive", device="phone"))
    forward = score_playlist_pairs(left, right)
    backward = score_playlist_pairs(tuple(reversed(left)), tuple(reversed(right)))
    assert forward == backward
    assert [proposal.score_bps for proposal in forward] == sorted(
        (proposal.score_bps for proposal in forward), reverse=True
    )
    assert len({proposal.pair_id for proposal in forward}) == len(forward)


def test_discovery_pair_id_is_stable_and_order_independent() -> None:
    left = candidate("Road Trip")
    right = candidate("Road-Trip", device="phone")
    assert discovery_pair_id(left, right) == discovery_pair_id(right, left)
    assert discovery_pair_id(left, right) == discovery_pair_id(left, right)


def test_discovery_rejects_bad_inputs_and_enforces_caps() -> None:
    with pytest.raises(InvalidDiscoveryInputError):
        score_playlist_pairs((candidate("Road Trip"),), (candidate("Road Trip", device="pc", filename="b"),))
    with pytest.raises(InvalidDiscoveryInputError):
        score_playlist_pairs(
            (candidate("Road Trip", filename="same"), candidate("Road Trip", filename="same")),
            (candidate("Road Trip", device="phone"),),
        )
    with pytest.raises(DiscoveryLimitError):
        score_playlist_pairs(
            (candidate("A"), candidate("B"), candidate("C")),
            (candidate("A", device="phone"),),
            max_headers_per_side=2,
        )
    with pytest.raises(DiscoveryLimitError):
        score_playlist_pairs(
            (candidate("A1"), candidate("A2"), candidate("A3")),
            (candidate("B1", device="phone"), candidate("B2", device="phone")),
            max_comparisons=5,
        )


def test_discovery_returns_empty_for_an_empty_side() -> None:
    assert score_playlist_pairs((), (candidate("Road Trip", device="phone"),)) == ()
    assert score_playlist_pairs((candidate("Road Trip"),), ()) == ()


def test_candidate_rejects_invalid_shape() -> None:
    with pytest.raises(InvalidDiscoveryInputError):
        PlaylistCandidate(
            device_id=DeviceId("pc"),
            location=make_location("phone", "/storage/emulated/0/Music/Playlists/a.m3u8"),
            name="Road Trip",
        )
    with pytest.raises(InvalidDiscoveryInputError):
        PlaylistCandidate(
            device_id=DeviceId("pc"),
            location=make_location("pc", r"C:\Music\Playlists\a.m3u8"),
            name=" ",
        )
    with pytest.raises(InvalidDiscoveryInputError):
        PlaylistCandidate(
            device_id=DeviceId("pc"),
            location=make_location("pc", r"C:\Music\Playlists\a.m3u8"),
            name="Road Trip",
            complete=cast(bool, 1),
        )
