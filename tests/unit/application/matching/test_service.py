"""Matching service orchestration: many-to-many, self-pairs and weighted scores."""

from __future__ import annotations

import pytest

from factories.application import make_entry
from factories.matching import FakeMatchingReads, FakeMatchingUoWFactory, make_matching_track
from syncope.application.dto.tasks import TaskId
from syncope.application.errors import InvalidRequestError
from syncope.application.matching.ports import MatchingOutcome, MatchSide
from syncope.application.matching.service import MatchingService
from syncope.application.settings.pairs import DirectoryPairs
from syncope.application.settings.policies import MatchingSettings
from syncope.config.converters import to_directory_pairs, to_matching_settings
from syncope.config.models import (
    AppConfig,
    DevicesConfig,
    FilenameRuleConfig,
    MatchingConfig,
    TagsRuleConfig,
    WindowsDeviceConfig,
)
from syncope.config.pairs import DirectoryPairsConfig
from syncope.domain.devices.models import DeviceKind


def settings(config: MatchingConfig) -> MatchingSettings:
    app = AppConfig(
        schema_version=1,
        devices=DevicesConfig(
            master="pc",
            items=(WindowsDeviceConfig(kind="windows", id="pc", name="pc"),),
        ),
        matching=config,
    )
    return to_matching_settings(app)


def tags_config(*, accept_score: float | None = None, rule_id: str = "tags", weight: float = 1.0) -> MatchingConfig:
    return MatchingConfig(
        accept_score=accept_score,
        rules=(
            TagsRuleConfig(
                id=rule_id,
                kind="tags",
                priority=10,
                weight=weight,
                duration_tolerance_seconds=0,
                fuzzy=False,
            ),
        ),
    )


async def run(
    config: MatchingConfig,
    local: tuple = (),
    remote: tuple = (),
    *,
    pairs: DirectoryPairs | None = None,
) -> tuple[MatchingOutcome, list]:
    reads = FakeMatchingReads({MatchSide.LOCAL: local, MatchSide.REMOTE: remote})
    service = MatchingService(FakeMatchingUoWFactory(reads), settings(config), pairs)
    preparation = service.prepare(make_entry("pc"), make_entry("phone", kind=DeviceKind.ANDROID), None)
    progress: list = []
    outcome = await service.execute(
        preparation,
        task_id=TaskId("task"),
        on_progress=progress.append,
        is_stopping=lambda: False,
    )
    return outcome, progress


async def test_many_to_many_candidates_are_allowed() -> None:
    local = (make_matching_track("local"),)
    remote = (
        make_matching_track("remote-1", side=MatchSide.REMOTE),
        make_matching_track("remote-2", side=MatchSide.REMOTE),
    )
    outcome, _ = await run(tags_config(), local, remote)

    assert [(item.local_track_id.value, item.remote_track_id.value) for item in outcome.candidates] == [
        ("local", "remote-1"),
        ("local", "remote-2"),
    ]
    assert outcome.progress.candidate_pairs == 2
    assert outcome.progress.accepted == 2 and outcome.progress.rejected == 0


async def test_empty_side_is_a_complete_report_with_unmatched_tracks() -> None:
    outcome, _ = await run(
        tags_config(),
        (),
        (make_matching_track("remote", side=MatchSide.REMOTE),),
    )

    assert outcome.candidates == ()
    assert outcome.progress.candidate_pairs == 0
    assert outcome.progress.unmatched_local == 0
    assert outcome.progress.unmatched_remote == 1
    assert [track.track_id.value for track in outcome.report.unmatched_remote] == ["remote"]


async def test_self_pair_is_dropped_but_the_track_can_match_another_identity() -> None:
    local = (make_matching_track("same"),)
    remote = (
        make_matching_track("same", side=MatchSide.REMOTE),
        make_matching_track("other", side=MatchSide.REMOTE),
    )
    outcome, _ = await run(tags_config(), local, remote)

    assert [(item.local_track_id.value, item.remote_track_id.value) for item in outcome.candidates] == [
        ("same", "other")
    ]
    assert [track.track_id.value for track in outcome.report.unmatched_remote] == ["same"]


async def test_candidates_and_evidence_have_deterministic_order() -> None:
    local = (
        make_matching_track("b"),
        make_matching_track("a"),
    )
    remote = (
        make_matching_track("d", side=MatchSide.REMOTE),
        make_matching_track("c", side=MatchSide.REMOTE),
    )
    outcome, _ = await run(tags_config(), local, remote)

    assert [(item.local_track_id.value, item.remote_track_id.value) for item in outcome.candidates] == [
        ("a", "c"),
        ("a", "d"),
        ("b", "c"),
        ("b", "d"),
    ]


async def test_weighted_score_uses_only_rules_with_evidence() -> None:
    config = MatchingConfig(
        accept_score=0.95,
        rules=(
            TagsRuleConfig(
                id="tags",
                kind="tags",
                priority=10,
                weight=1.0,
                duration_tolerance_seconds=0,
                fuzzy=True,
                min_similarity=0.8,
            ),
            FilenameRuleConfig(id="filename", kind="filename", priority=20, weight=3.0),
        ),
    )
    local = (make_matching_track("local", artist="artist", title="title", filename="song.mp3"),)
    remote = (
        make_matching_track(
            "remote",
            side=MatchSide.REMOTE,
            artist="artyst",
            title="title",
            filename="song.flac",
        ),
    )
    outcome, _ = await run(config, local, remote)

    candidate = outcome.candidates[0]
    assert candidate.weighted_score == pytest.approx((5 / 6 * 1.0 + 1.0 * 3.0) / 4.0)
    assert candidate.accepted is True
    assert [item.rule_id for item in candidate.evidence] == ["tags", "filename"]


async def test_rejected_candidates_stay_candidates_and_are_not_unmatched() -> None:
    local = (make_matching_track("local", artist="artist", title="title"),)
    remote = (make_matching_track("remote", side=MatchSide.REMOTE, artist="artyst", title="title"),)
    config = MatchingConfig(
        accept_score=0.99,
        rules=(
            TagsRuleConfig(
                id="tags",
                kind="tags",
                priority=10,
                weight=1.0,
                duration_tolerance_seconds=0,
                fuzzy=True,
                min_similarity=0.8,
            ),
        ),
    )
    outcome, _ = await run(config, local, remote)

    assert outcome.progress.rejected == 1
    assert outcome.report.unmatched_local == () and outcome.report.unmatched_remote == ()
    assert outcome.candidates[0].accepted is False


async def test_duplicate_rule_ids_are_not_repeated_in_evidence() -> None:
    config = MatchingConfig(
        rules=(
            TagsRuleConfig(id="tags-a", kind="tags", priority=10, weight=1.0, fuzzy=False),
            TagsRuleConfig(id="tags-b", kind="tags", priority=20, weight=1.0, fuzzy=False),
        )
    )
    local = (make_matching_track("local"),)
    remote = (make_matching_track("remote", side=MatchSide.REMOTE),)
    outcome, _ = await run(config, local, remote)

    assert len(outcome.candidates) == 1
    assert [item.rule_id for item in outcome.candidates[0].evidence] == ["tags-a", "tags-b"]


async def test_no_positive_weight_rule_is_rejected_before_execution() -> None:
    config = MatchingConfig(
        rules=(TagsRuleConfig(id="tags", kind="tags", priority=10, weight=0.0),),
    )
    service = MatchingService(FakeMatchingUoWFactory(FakeMatchingReads({})), settings(config))

    with pytest.raises(InvalidRequestError, match="positive weight"):
        service.prepare(make_entry("pc"), make_entry("phone", kind=DeviceKind.ANDROID), None)


async def test_pair_scope_is_restricted_to_pair_roots_and_exclusions() -> None:
    pairs = to_directory_pairs(
        DirectoryPairsConfig.model_validate(
            {
                "schema_version": 1,
                "pairs": [
                    {
                        "id": "pair",
                        "slot": "music",
                        "paths": {
                            "pc": r"C:\Music",
                            "phone": "/storage/emulated/0/Music",
                        },
                        "excluded": {"pc": [r"C:\Music\Skip"]},
                    }
                ],
            }
        )
    )
    service = MatchingService(FakeMatchingUoWFactory(FakeMatchingReads({})), settings(tags_config()), pairs)
    preparation = service.prepare(
        make_entry("pc"),
        make_entry("phone", kind=DeviceKind.ANDROID),
        "pair",
    )

    assert preparation.scope.scope == "pair"
    assert preparation.scope.pair_id == "pair"
    assert preparation.scope.pair_slot == "music"
    assert preparation.scope.local_roots == (r"C:\Music",)
    assert preparation.scope.local_excluded == (r"C:\Music\Skip",)
    assert preparation.scope.remote_roots == ("/storage/emulated/0/Music",)
    assert preparation.context.scope == "pair"
    assert preparation.context.scope_fingerprint == preparation.scope.fingerprint


async def test_pair_requires_both_selected_sides() -> None:
    pairs = to_directory_pairs(
        DirectoryPairsConfig.model_validate(
            {
                "schema_version": 1,
                "pairs": [
                    {
                        "id": "pair",
                        "slot": "music",
                        "paths": {"pc": r"C:\Music", "phone": "/storage/emulated/0/Music"},
                    }
                ],
            }
        )
    )
    service = MatchingService(FakeMatchingUoWFactory(FakeMatchingReads({})), settings(tags_config()), pairs)

    with pytest.raises(InvalidRequestError, match="no path"):
        service.prepare(make_entry("pc"), make_entry("tablet", kind=DeviceKind.ANDROID), "pair")


async def test_policy_fingerprint_ignores_yaml_rule_order() -> None:
    first = MatchingConfig(
        rules=(
            TagsRuleConfig(id="tags", kind="tags", priority=10, weight=1.0, fuzzy=False),
            FilenameRuleConfig(id="filename", kind="filename", priority=20, weight=1.0),
        )
    )
    second = MatchingConfig(
        rules=(
            FilenameRuleConfig(id="filename", kind="filename", priority=20, weight=1.0),
            TagsRuleConfig(id="tags", kind="tags", priority=10, weight=1.0, fuzzy=False),
        )
    )
    local = make_entry("pc")
    remote = make_entry("phone", kind=DeviceKind.ANDROID)
    first_service = MatchingService(FakeMatchingUoWFactory(FakeMatchingReads({})), settings(first))
    second_service = MatchingService(FakeMatchingUoWFactory(FakeMatchingReads({})), settings(second))

    assert (
        first_service.prepare(local, remote, None).policy.fingerprint
        == second_service.prepare(local, remote, None).policy.fingerprint
    )
