"""Domain models for track matching (Match Pipeline, ADR-0009)."""

from dataclasses import dataclass
from enum import StrEnum
from math import isfinite

from syncope.domain.matching.errors import InvalidMatchEvidenceError, InvalidMatchReportError
from syncope.domain.tracks.models import Track


class MatchRuleKind(StrEnum):
    """Built-in categories; plugins may use their own string category."""

    TAGS = "tags"
    FILENAME = "filename"
    FAST_HASH = "fast_hash"
    FULL_HASH = "full_hash"


@dataclass(frozen=True, slots=True)
class MatchEvidence:
    """Score produced by a single matching rule."""

    kind: str
    score: float
    rule_id: str | None = None

    def __post_init__(self) -> None:
        if not self.kind.strip() or not isfinite(self.score) or not 0 <= self.score <= 1:
            raise InvalidMatchEvidenceError("rule category must be non-empty and raw score must be finite in [0, 1]")
        if self.rule_id is None:
            object.__setattr__(self, "rule_id", str(self.kind))
        elif not self.rule_id.strip():
            raise InvalidMatchEvidenceError("rule id must not be empty")


@dataclass(frozen=True, slots=True)
class TrackMatch:
    """A match between two copies of one track: one track per side.

    `local` is the track from the scanned (local) library, `remote` is the
    matching track from the other device. Each configured rule_id contributes
    at most one evidence. `total_score` is the raw sum of scores —
    weights from config are applied in the application layer.
    """

    local: Track
    remote: Track
    evidence: tuple[MatchEvidence, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence", tuple(self.evidence))
        if not self.evidence:
            raise InvalidMatchEvidenceError("match evidence must not be empty")
        kinds = [item.rule_id for item in self.evidence]
        if len(kinds) != len(set(kinds)):
            raise InvalidMatchEvidenceError("match evidence must contain at most one entry per rule id")

    @property
    def total_score(self) -> float:
        """Raw (unweighted) sum of evidence scores."""
        return sum(item.score for item in self.evidence)

    def get_scores(self) -> dict[str, float]:
        """Per-rule raw scores; weights from config are applied in the application layer."""
        return {str(item.rule_id): item.score for item in self.evidence}


@dataclass(frozen=True, slots=True)
class MatchReport:
    """Short-lived pipeline output: candidates plus tracks unmatched on each side.

    `matches` are candidates, not accepted matches; many-to-many relations are
    allowed. `unmatched_local` / `unmatched_remote` contain tracks that appear
    in no candidate on their side by stable `TrackId`. A report is not a frozen
    audit fact about mutable tracks; persisted evidence and versioning belong to
    the application/matching layer.
    """

    matches: tuple[TrackMatch, ...]
    unmatched_local: tuple[Track, ...]
    unmatched_remote: tuple[Track, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "matches", tuple(self.matches))
        object.__setattr__(self, "unmatched_local", tuple(self.unmatched_local))
        object.__setattr__(self, "unmatched_remote", tuple(self.unmatched_remote))
        matched_local = {candidate.local.track_id for candidate in self.matches}
        matched_remote = {candidate.remote.track_id for candidate in self.matches}
        for name, unmatched, matched in (
            ("unmatched_local", self.unmatched_local, matched_local),
            ("unmatched_remote", self.unmatched_remote, matched_remote),
        ):
            ids = [track.track_id for track in unmatched]
            if len(ids) != len(set(ids)):
                raise InvalidMatchReportError(f"{name} must not repeat a track id")
            if matched.intersection(ids):
                raise InvalidMatchReportError(f"{name} must not contain a track with a candidate match")
