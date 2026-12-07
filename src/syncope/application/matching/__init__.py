"""Public application facade of the matching slice."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from syncope.application.matching.ports import (
    DEFAULT_MATCHING_LIMITS,
    MATCHING_ALGORITHM_VERSION,
    FastHashRuleSpec,
    FilenameRuleSpec,
    FullHashRuleSpec,
    MatchingExecutorProtocol,
    MatchingLimits,
    MatchingOutcome,
    MatchingPolicy,
    MatchingPreparation,
    MatchingProgress,
    MatchingReadRepositoryProtocol,
    MatchingRuleProtocol,
    MatchingRuleSpec,
    MatchingScope,
    MatchingSideScope,
    MatchingSummary,
    MatchingTrack,
    MatchingUnitOfWorkFactory,
    MatchingUnitOfWorkProtocol,
    MatchSide,
    RuleCandidate,
    ScoredCandidate,
    TagsRuleSpec,
)

if TYPE_CHECKING:
    from syncope.application.matching.service import MatchingService


def __getattr__(name: str) -> Any:
    if name == "MatchingService":
        value = importlib.import_module("syncope.application.matching.service").MatchingService
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "DEFAULT_MATCHING_LIMITS",
    "MATCHING_ALGORITHM_VERSION",
    "FastHashRuleSpec",
    "FilenameRuleSpec",
    "FullHashRuleSpec",
    "MatchSide",
    "MatchingExecutorProtocol",
    "MatchingLimits",
    "MatchingOutcome",
    "MatchingPolicy",
    "MatchingPreparation",
    "MatchingProgress",
    "MatchingReadRepositoryProtocol",
    "MatchingRuleProtocol",
    "MatchingRuleSpec",
    "MatchingScope",
    "MatchingService",
    "MatchingSideScope",
    "MatchingSummary",
    "MatchingTrack",
    "MatchingUnitOfWorkFactory",
    "MatchingUnitOfWorkProtocol",
    "RuleCandidate",
    "ScoredCandidate",
    "TagsRuleSpec",
]
