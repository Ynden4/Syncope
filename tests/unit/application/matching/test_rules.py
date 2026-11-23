"""Pure built-in matching rules: normalization, boundaries and hash compatibility."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from factories.matching import make_hash, make_matching_track, make_observation
from syncope.application.matching.builtin_rules import (
    FastHashRule,
    FilenameRule,
    FullHashRule,
    TagsRule,
    levenshtein_similarity,
    normalize_comparison_text,
    normalize_filename,
)
from syncope.application.matching.ports import (
    DEFAULT_MATCHING_LIMITS,
    FastHashRuleSpec,
    FilenameRuleSpec,
    FullHashRuleSpec,
    MatchingRuleProtocol,
    MatchingTrack,
    MatchSide,
    RuleCandidate,
    TagsRuleSpec,
)


async def collect(
    rule: MatchingRuleProtocol,
    local: tuple[MatchingTrack, ...],
    remote: tuple[MatchingTrack, ...],
) -> list[RuleCandidate]:
    return [
        candidate
        async for candidate in rule.match(
            local,
            remote,
            is_stopping=lambda: False,
            on_checks=lambda count: None,
            limits=DEFAULT_MATCHING_LIMITS,
        )
    ]


def tags_rule(**kwargs: object) -> TagsRule:
    return TagsRule(
        TagsRuleSpec(
            id="tags",
            priority=10,
            weight=1.0,
            duration_tolerance_seconds=int(kwargs.get("tolerance", 2)),
            fuzzy=bool(kwargs.get("fuzzy", True)),
            min_similarity=float(kwargs.get("min_similarity", 0.9)),
        )
    )


def test_comparison_text_is_nfkc_casefolded_and_collapsed() -> None:
    assert normalize_comparison_text("  \uff21\uff32\uff34\uff29\uff33\uff34 \t  Name ") == "artist name"
    assert normalize_comparison_text("   ") is None
    assert normalize_comparison_text(None) is None


def test_filename_normalization_strips_only_the_last_extension() -> None:
    assert normalize_filename("Song.Name.MP3", case_sensitive=False, strip_extension=True) == "song.name"
    assert normalize_filename("Song.MP3", case_sensitive=True, strip_extension=False) == "Song.MP3"
    assert normalize_filename(".mp3", case_sensitive=False, strip_extension=True) == ".mp3"
    assert normalize_filename("   ", case_sensitive=False, strip_extension=True) is None


def test_bounded_levenshtein_similarity_is_inclusive_at_the_threshold() -> None:
    assert levenshtein_similarity("artist", "artyst", min_similarity=0.8) == pytest.approx(5 / 6)
    assert levenshtein_similarity("artist", "artyst", min_similarity=0.9) is None
    assert levenshtein_similarity("artist", "artist", min_similarity=1.0) == 1.0


async def test_tags_exact_match_and_duration_boundary() -> None:
    local = make_matching_track("local", duration=100)
    inside = make_matching_track("inside", side=MatchSide.REMOTE, duration=102)
    outside = make_matching_track("outside", side=MatchSide.REMOTE, duration=103)

    found = await collect(tags_rule(tolerance=2), (local,), (inside, outside))

    assert [(item.local_track_id.value, item.remote_track_id.value, item.score) for item in found] == [
        ("local", "inside", 1.0)
    ]


async def test_tags_missing_fields_give_no_evidence() -> None:
    local = make_matching_track("local", artist=None)
    remote = make_matching_track("remote", side=MatchSide.REMOTE, artist=None)

    assert await collect(tags_rule(), (local,), (remote,)) == []


async def test_tags_fuzzy_threshold_and_window() -> None:
    local = make_matching_track("local", artist="artist", title="title", duration=100)
    near = make_matching_track("near", side=MatchSide.REMOTE, artist="artyst", title="title", duration=100)
    far = make_matching_track("far", side=MatchSide.REMOTE, artist="artyst", title="title", duration=200)

    found = await collect(tags_rule(tolerance=0, fuzzy=True, min_similarity=0.8), (local,), (near, far))

    assert [item.remote_track_id.value for item in found] == ["near"]
    assert found[0].score == pytest.approx(5 / 6)


async def test_tags_strict_mode_rejects_non_exact_values() -> None:
    local = make_matching_track("local", artist="artist", title="title")
    remote = make_matching_track("remote", side=MatchSide.REMOTE, artist="artyst", title="title")

    assert await collect(tags_rule(fuzzy=False), (local,), (remote,)) == []


async def test_filename_strips_extension_and_folds_case() -> None:
    rule = FilenameRule(
        FilenameRuleSpec(id="filename", priority=20, weight=1.0, case_sensitive=False, strip_extension=True)
    )
    local = make_matching_track("local", filename="Song.MP3")
    remote = make_matching_track("remote", side=MatchSide.REMOTE, filename="song.flac")

    found = await collect(rule, (local,), (remote,))

    assert [(item.remote_track_id.value, item.score) for item in found] == [("remote", 1.0)]


async def test_filename_rule_checks_cancellation_inside_a_large_bucket() -> None:
    rule = FilenameRule(
        FilenameRuleSpec(id="filename", priority=20, weight=1.0, case_sensitive=False, strip_extension=True)
    )
    local = make_matching_track("local", filename="song.mp3")
    remote = tuple(
        make_matching_track(f"remote-{index:04d}", side=MatchSide.REMOTE, filename="song.flac") for index in range(1000)
    )
    calls = 0

    def stopping() -> bool:
        nonlocal calls
        calls += 1
        return True

    found = [
        candidate
        async for candidate in rule.match(
            (local,),
            remote,
            is_stopping=stopping,
            on_checks=lambda count: None,
            limits=DEFAULT_MATCHING_LIMITS,
        )
    ]

    assert len(found) == 256
    assert calls == 1


async def test_filename_case_sensitive_and_no_strip() -> None:
    sensitive = FilenameRule(
        FilenameRuleSpec(id="filename", priority=20, weight=1.0, case_sensitive=True, strip_extension=True)
    )
    keep_extension = FilenameRule(
        FilenameRuleSpec(id="filename", priority=20, weight=1.0, case_sensitive=False, strip_extension=False)
    )
    local = make_matching_track("local", filename="Song.MP3")
    remote = make_matching_track("remote", side=MatchSide.REMOTE, filename="song.flac")

    assert await collect(sensitive, (local,), (remote,)) == []
    assert await collect(keep_extension, (local,), (remote,)) == []


async def test_fast_hash_requires_identical_policy_and_positive_coverage() -> None:
    rule = FastHashRule(FastHashRuleSpec(id="fast_hash", priority=30, weight=2.0))
    local = make_matching_track(
        "local",
        observations=(make_observation(fast_hash=make_hash("d", hashed_bytes=100, prefix_bytes=100)),),
    )
    same = make_matching_track(
        "same",
        side=MatchSide.REMOTE,
        observations=(
            make_observation(device_id="phone", fast_hash=make_hash("d", hashed_bytes=100, prefix_bytes=100)),
        ),
    )
    other_algorithm = make_matching_track(
        "other",
        side=MatchSide.REMOTE,
        observations=(
            make_observation(
                device_id="phone",
                fast_hash=make_hash("d", hashed_bytes=100, prefix_bytes=100, algorithm="md5"),
            ),
        ),
    )
    zero_coverage = make_matching_track(
        "zero",
        side=MatchSide.REMOTE,
        observations=(make_observation(device_id="phone", fast_hash=make_hash("d", hashed_bytes=0, prefix_bytes=100)),),
    )

    found = await collect(rule, (local,), (same, other_algorithm, zero_coverage))

    assert [(item.remote_track_id.value, item.score) for item in found] == [("same", 1.0)]


async def test_fast_hash_different_size_is_a_weak_prefix_candidate() -> None:
    rule = FastHashRule(FastHashRuleSpec(id="fast_hash", priority=30, weight=2.0))
    local = make_matching_track(
        "local",
        observations=(make_observation(size=100, fast_hash=make_hash("d", hashed_bytes=100, prefix_bytes=100)),),
    )
    remote = make_matching_track(
        "remote",
        side=MatchSide.REMOTE,
        observations=(
            make_observation(
                device_id="phone",
                size=200,
                fast_hash=make_hash("d", hashed_bytes=100, prefix_bytes=100),
            ),
        ),
    )

    found = await collect(rule, (local,), (remote,))

    assert [(item.remote_track_id.value, item.score) for item in found] == [("remote", 0.5)]


async def test_fast_hash_never_compares_full_observations() -> None:
    rule = FastHashRule(FastHashRuleSpec(id="fast_hash", priority=30, weight=2.0))
    local = make_matching_track("local", observations=(make_observation(fast_hash=make_hash("d")),))
    remote = make_matching_track(
        "remote",
        side=MatchSide.REMOTE,
        observations=(make_observation(device_id="phone", full_hash=make_hash("d")),),
    )

    assert await collect(rule, (local,), (remote,)) == []


async def test_full_hash_requires_complete_whole_file_observations() -> None:
    rule = FullHashRule(FullHashRuleSpec(id="full_hash", priority=40, weight=3.0))
    local = make_matching_track(
        "local",
        observations=(make_observation(size=100, full_hash=make_hash("d", hashed_bytes=100, prefix_bytes=None)),),
    )
    complete = make_matching_track(
        "complete",
        side=MatchSide.REMOTE,
        observations=(
            make_observation(
                device_id="phone",
                size=100,
                full_hash=make_hash("d", hashed_bytes=100, prefix_bytes=None),
            ),
        ),
    )
    partial = make_matching_track(
        "partial",
        side=MatchSide.REMOTE,
        observations=(
            make_observation(
                device_id="phone",
                size=100,
                full_hash=make_hash("d", hashed_bytes=100, prefix_bytes=100),
            ),
        ),
    )

    found = await collect(rule, (local,), (complete, partial))

    assert [item.remote_track_id.value for item in found] == ["complete"]


async def test_indexed_tags_match_matches_brute_force_oracle() -> None:
    local = (
        make_matching_track("l1", artist="alpha", title="one", duration=100),
        make_matching_track("l2", artist="beta", title="two", duration=300),
    )
    remote = (
        make_matching_track("r1", side=MatchSide.REMOTE, artist="alpha", title="one", duration=101),
        make_matching_track("r2", side=MatchSide.REMOTE, artist="beta", title="two", duration=302),
        make_matching_track("r3", side=MatchSide.REMOTE, artist="gamma", title="three", duration=100),
    )
    expected = {
        (left.track_id.value, right.track_id.value)
        for left in local
        for right in remote
        if left.artist == right.artist and left.title == right.title and abs(left.duration - right.duration) <= 2
    }

    found = await collect(tags_rule(tolerance=2), local, remote)

    assert {(item.local_track_id.value, item.remote_track_id.value) for item in found} == expected


def test_rule_match_is_an_async_iterator() -> None:
    rule = tags_rule()
    iterator: AsyncIterator[RuleCandidate] = rule.match(
        (),
        (),
        is_stopping=lambda: False,
        on_checks=lambda count: None,
        limits=DEFAULT_MATCHING_LIMITS,
    )
    assert hasattr(iterator, "__aiter__")
