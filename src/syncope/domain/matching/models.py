"""Domain models for track matching (Match Pipeline, ADR-0009)."""

from dataclasses import dataclass
from enum import StrEnum

from syncope.domain.matching.errors import InvalidMatchEvidenceError
from syncope.domain.tracks.models import Track


class MatchRuleKind(StrEnum):
    """Kinds of matching rules (ADR-0009); the list is open for extension."""

    TAGS = "tags"
    FILENAME = "filename"
    FAST_HASH = "fast_hash"
    FULL_HASH = "full_hash"


@dataclass(frozen=True, slots=True)
class MatchEvidence:
    """Score produced by a single matching rule."""

    kind: MatchRuleKind
    score: float


@dataclass(frozen=True, slots=True)
class TrackMatch:
    """A match between two copies of one track: one track per side.

    `local` is the track from the scanned (local) library, `remote` is the
    matching track from the other device. Every rule contributes at most one
    evidence (enforced below). `total_score` is the raw sum of scores —
    weights from config are applied in the application layer.
    """

    local: Track
    remote: Track
    evidence: tuple[MatchEvidence, ...]

    def __post_init__(self) -> None:
        if not self.evidence:
            raise InvalidMatchEvidenceError("match evidence must not be empty")
        kinds = [item.kind for item in self.evidence]
        if len(kinds) != len(set(kinds)):
            raise InvalidMatchEvidenceError("match evidence must contain at most one entry per rule kind")

    @property
    def total_score(self) -> float:
        """Raw (unweighted) sum of evidence scores."""
        return sum(item.score for item in self.evidence)

    def get_scores(self) -> dict[MatchRuleKind, float]:
        """Per-rule raw scores; weights from config are applied in the application layer."""
        return {item.kind: item.score for item in self.evidence}


@dataclass(frozen=True, slots=True)
class MatchReport:
    """Pipeline output: matches plus tracks unmatched on each side."""

    matches: tuple[TrackMatch, ...]
    unmatched_local: tuple[Track, ...]
    unmatched_remote: tuple[Track, ...]
