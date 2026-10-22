"""Unit tests for the match pipeline models (ADR-0009)."""

import dataclasses

import pytest

from factories.tracks import make_track
from syncope.domain.matching.errors import InvalidMatchEvidenceError
from syncope.domain.matching.models import MatchEvidence, MatchReport, MatchRuleKind, TrackMatch


class TestMatchRuleKind:
    """Rule kinds are open for extension but start with the four known ones."""

    @pytest.mark.parametrize(
        ("kind", "expected"),
        [
            (MatchRuleKind.TAGS, "tags"),
            (MatchRuleKind.FILENAME, "filename"),
            (MatchRuleKind.FAST_HASH, "fast_hash"),
            (MatchRuleKind.FULL_HASH, "full_hash"),
        ],
    )
    def test_rule_kind_values(self, kind: MatchRuleKind, expected: str) -> None:
        assert kind.value == expected


class TestMatchEvidence:
    """A single rule contributes exactly one score."""

    def test_evidence_keeps_kind_and_score(self) -> None:
        evidence = MatchEvidence(kind=MatchRuleKind.TAGS, score=0.75)

        assert evidence.kind is MatchRuleKind.TAGS
        assert evidence.score == 0.75

    def test_evidence_is_frozen(self) -> None:
        evidence = MatchEvidence(kind=MatchRuleKind.TAGS, score=0.75)

        with pytest.raises(dataclasses.FrozenInstanceError):
            evidence.score = 1.0


class TestTrackMatch:
    """`TrackMatch` joins two copies of a track through at most one evidence per rule."""

    @staticmethod
    def _match(*evidence: MatchEvidence) -> TrackMatch:
        return TrackMatch(local=make_track(artist="Local"), remote=make_track(artist="Remote"), evidence=evidence)

    def test_requires_evidence(self) -> None:
        with pytest.raises(InvalidMatchEvidenceError):
            self._match()

    def test_single_evidence_is_enough(self) -> None:
        match = self._match(MatchEvidence(kind=MatchRuleKind.FILENAME, score=1.0))

        assert match.total_score == 1.0

    def test_duplicate_rule_kinds_are_rejected(self) -> None:
        with pytest.raises(InvalidMatchEvidenceError):
            self._match(
                MatchEvidence(kind=MatchRuleKind.TAGS, score=1.0),
                MatchEvidence(kind=MatchRuleKind.TAGS, score=0.5),
            )

    def test_total_score_is_the_raw_sum(self) -> None:
        match = self._match(
            MatchEvidence(kind=MatchRuleKind.TAGS, score=1.0),
            MatchEvidence(kind=MatchRuleKind.FILENAME, score=0.5),
            MatchEvidence(kind=MatchRuleKind.FAST_HASH, score=0.25),
        )

        assert match.total_score == pytest.approx(1.75)

    def test_total_score_does_not_depend_on_evidence_order(self) -> None:
        tags = MatchEvidence(kind=MatchRuleKind.TAGS, score=0.4)
        filename = MatchEvidence(kind=MatchRuleKind.FILENAME, score=0.6)

        assert self._match(tags, filename).total_score == pytest.approx(self._match(filename, tags).total_score)

    def test_get_scores_maps_each_rule_to_its_score(self) -> None:
        match = self._match(
            MatchEvidence(kind=MatchRuleKind.TAGS, score=1.0),
            MatchEvidence(kind=MatchRuleKind.FULL_HASH, score=0.0),
        )

        assert match.get_scores() == {MatchRuleKind.TAGS: 1.0, MatchRuleKind.FULL_HASH: 0.0}

    def test_sides_are_kept_separately(self) -> None:
        local = make_track(artist="Local")
        remote = make_track(artist="Remote")

        match = TrackMatch(
            local=local,
            remote=remote,
            evidence=(MatchEvidence(kind=MatchRuleKind.TAGS, score=1.0),),
        )

        assert match.local is local
        assert match.remote is remote


class TestMatchReport:
    """The report keeps matches plus tracks unmatched on each side."""

    def test_report_collects_pipeline_output(self) -> None:
        local = make_track(artist="Local")
        remote = make_track(artist="Remote")
        match = TrackMatch(
            local=local,
            remote=remote,
            evidence=(MatchEvidence(kind=MatchRuleKind.TAGS, score=1.0),),
        )
        report = MatchReport(matches=(match,), unmatched_local=(local,), unmatched_remote=(remote,))

        assert report.matches == (match,)
        assert report.unmatched_local == (local,)
        assert report.unmatched_remote == (remote,)
