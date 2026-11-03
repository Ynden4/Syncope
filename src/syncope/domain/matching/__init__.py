"""Public facade for the match pipeline models (ADR-0009).

Domain errors are intentionally not re-exported; import them from
`syncope.domain.matching.errors`.
"""

from syncope.domain.matching.models import MatchEvidence, MatchReport, MatchRuleKind, TrackMatch

__all__ = [
    "MatchEvidence",
    "MatchReport",
    "MatchRuleKind",
    "TrackMatch",
]
