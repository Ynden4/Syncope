"""Application contracts of the matching slice (ADR-0009).

Pure rules consume immutable snapshots only: no SQL rows, no Pydantic models
and no live domain entities. The read port returns one side of a caller-owned
snapshot; the service opens a single read unit of work for both sides.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, Self

from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.tasks import MatchingTaskContext, MatchingTaskProgress, MatchingTaskSummary, TaskId
from syncope.domain.devices.models import DeviceId, DeviceKind
from syncope.domain.matching.models import MatchEvidence, MatchReport, MatchRuleKind
from syncope.domain.tracks.models import TrackId, TrackLocationObservation

MATCHING_ALGORITHM_VERSION = 1
"""Version of the built-in matching pipeline; part of the policy fingerprint."""

MAX_MATCHING_TRACKS_PER_SIDE = 100_000
MAX_MATCHING_RULE_CHECKS = 5_000_000
MAX_MATCHING_CANDIDATE_PAIRS = 250_000


class MatchSide(StrEnum):
    """One side of a two-device matching run."""

    LOCAL = "local"
    REMOTE = "remote"


@dataclass(frozen=True, slots=True)
class MatchingLimits:
    """Bounded execution limits; exceeding any limit fails the task."""

    max_tracks_per_side: int = MAX_MATCHING_TRACKS_PER_SIDE
    max_rule_checks: int = MAX_MATCHING_RULE_CHECKS
    max_candidate_pairs: int = MAX_MATCHING_CANDIDATE_PAIRS

    def __post_init__(self) -> None:
        for name, value in (
            ("max_tracks_per_side", self.max_tracks_per_side),
            ("max_rule_checks", self.max_rule_checks),
            ("max_candidate_pairs", self.max_candidate_pairs),
        ):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")


DEFAULT_MATCHING_LIMITS = MatchingLimits()


@dataclass(frozen=True, slots=True)
class MatchingScope:
    """Resolved physical scope of one matching run.

    `local_roots`/`remote_roots` are the only allowed track areas; an explicitly
    empty set matches nothing. `local_denied`/`remote_denied` are nested roots
    without the tracks role. A deeper allowed root re-allows its subtree.
    """

    local_device_id: DeviceId
    remote_device_id: DeviceId
    local_kind: DeviceKind
    remote_kind: DeviceKind
    pair_id: str | None = None
    pair_slot: str | None = None
    local_roots: tuple[str, ...] = ()
    local_denied: tuple[str, ...] = ()
    local_excluded: tuple[str, ...] = ()
    remote_roots: tuple[str, ...] = ()
    remote_denied: tuple[str, ...] = ()
    remote_excluded: tuple[str, ...] = ()
    scope: str = "device"
    fingerprint: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "local_roots", tuple(self.local_roots))
        object.__setattr__(self, "local_denied", tuple(self.local_denied))
        object.__setattr__(self, "local_excluded", tuple(self.local_excluded))
        object.__setattr__(self, "remote_roots", tuple(self.remote_roots))
        object.__setattr__(self, "remote_denied", tuple(self.remote_denied))
        object.__setattr__(self, "remote_excluded", tuple(self.remote_excluded))
        if self.local_device_id == self.remote_device_id:
            raise ValueError("matching requires two different devices")
        if not isinstance(self.local_kind, DeviceKind) or not isinstance(self.remote_kind, DeviceKind):
            raise ValueError("matching device kinds must be DeviceKind values")
        if self.scope not in ("device", "pair"):
            raise ValueError("matching scope must be 'device' or 'pair'")

    @property
    def local_allow(self) -> tuple[str, ...]:
        """Alias for the explicitly allowed local roots."""
        return self.local_roots

    @property
    def local_deny(self) -> tuple[str, ...]:
        """Alias for the role-denied local roots."""
        return self.local_denied

    @property
    def remote_allow(self) -> tuple[str, ...]:
        """Alias for the explicitly allowed remote roots."""
        return self.remote_roots

    @property
    def remote_deny(self) -> tuple[str, ...]:
        """Alias for the role-denied remote roots."""
        return self.remote_denied


@dataclass(frozen=True, slots=True)
class MatchingSideScope:
    """One side of the scoped snapshot requested from the read repository."""

    device_id: DeviceId
    kind: DeviceKind
    side: MatchSide
    roots: tuple[str, ...] = ()
    denied: tuple[str, ...] = ()
    excluded: tuple[str, ...] = ()
    limit: int = MAX_MATCHING_TRACKS_PER_SIDE

    def __post_init__(self) -> None:
        object.__setattr__(self, "roots", tuple(self.roots))
        object.__setattr__(self, "denied", tuple(self.denied))
        object.__setattr__(self, "excluded", tuple(self.excluded))
        if not isinstance(self.side, MatchSide):
            raise ValueError("matching side must be a MatchSide")
        if type(self.limit) is not int or self.limit <= 0:
            raise ValueError("matching side limit must be a positive integer")


@dataclass(frozen=True, slots=True)
class MatchingTrack:
    """One track identity on one side, with scoped hash observations only."""

    track_id: TrackId
    filename: str
    artist: str | None
    title: str | None
    duration: int
    side: MatchSide
    observations: tuple[TrackLocationObservation, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "observations", tuple(self.observations))
        if not isinstance(self.track_id, TrackId):
            raise ValueError("matching track requires a TrackId")
        if not isinstance(self.filename, str) or not self.filename.strip():
            raise ValueError("matching track filename must not be empty")
        if type(self.duration) is not int or self.duration <= 0:
            raise ValueError("matching track duration must be a positive integer")
        if not isinstance(self.side, MatchSide):
            raise ValueError("matching track side must be a MatchSide")


@dataclass(frozen=True, slots=True)
class TagsRuleSpec:
    """Validated tags rule settings consumed by the pure rule."""

    id: str
    priority: int
    weight: float
    duration_tolerance_seconds: int
    fuzzy: bool
    min_similarity: float
    kind: MatchRuleKind = MatchRuleKind.TAGS


@dataclass(frozen=True, slots=True)
class FilenameRuleSpec:
    """Validated filename rule settings consumed by the pure rule."""

    id: str
    priority: int
    weight: float
    case_sensitive: bool
    strip_extension: bool
    kind: MatchRuleKind = MatchRuleKind.FILENAME


@dataclass(frozen=True, slots=True)
class FastHashRuleSpec:
    """Validated fast-hash rule settings consumed by the pure rule."""

    id: str
    priority: int
    weight: float
    kind: MatchRuleKind = MatchRuleKind.FAST_HASH


@dataclass(frozen=True, slots=True)
class FullHashRuleSpec:
    """Validated full-hash rule settings consumed by the pure rule."""

    id: str
    priority: int
    weight: float
    kind: MatchRuleKind = MatchRuleKind.FULL_HASH


type MatchingRuleSpec = TagsRuleSpec | FilenameRuleSpec | FastHashRuleSpec | FullHashRuleSpec


@dataclass(frozen=True, slots=True)
class MatchingPolicy:
    """Effective rules in priority order, acceptance threshold and limits."""

    rules: tuple[MatchingRuleSpec, ...]
    accept_score: float | None
    limits: MatchingLimits = DEFAULT_MATCHING_LIMITS
    algorithm_version: int = MATCHING_ALGORITHM_VERSION
    fingerprint: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "rules", tuple(self.rules))
        if not self.rules:
            raise ValueError("matching policy requires at least one active rule")
        if self.accept_score is not None and not 0 <= self.accept_score <= 1:
            raise ValueError("accept_score must be in [0, 1] or None")
        if type(self.algorithm_version) is not int or self.algorithm_version < 1:
            raise ValueError("matching algorithm version must be a positive integer")


@dataclass(frozen=True, slots=True)
class RuleCandidate:
    """One raw rule hit before evidence merging."""

    rule_id: str
    kind: MatchRuleKind
    local_track_id: TrackId
    remote_track_id: TrackId
    score: float


@dataclass(frozen=True, slots=True)
class ScoredCandidate:
    """Weighted, accepted/rejected projection of one raw `TrackMatch`."""

    local_track_id: TrackId
    remote_track_id: TrackId
    weighted_score: float
    accepted: bool
    evidence: tuple[MatchEvidence, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence", tuple(self.evidence))


@dataclass(frozen=True, slots=True)
class MatchingOutcome:
    """Transient full result returned only to the caller that awaited the task."""

    report: MatchReport
    candidates: tuple[ScoredCandidate, ...]
    accepted: tuple[ScoredCandidate, ...]
    rejected: tuple[ScoredCandidate, ...]
    progress: MatchingTaskProgress
    scope: MatchingScope
    policy: MatchingPolicy

    def __post_init__(self) -> None:
        object.__setattr__(self, "candidates", tuple(self.candidates))
        object.__setattr__(self, "accepted", tuple(self.accepted))
        object.__setattr__(self, "rejected", tuple(self.rejected))


@dataclass(frozen=True, slots=True)
class MatchingPreparation:
    """Validated request frozen before the journal entry is created."""

    scope: MatchingScope
    policy: MatchingPolicy
    context: MatchingTaskContext


class MatchingReadRepositoryProtocol(Protocol):
    """Read one side from the caller-owned snapshot; never commits."""

    async def load_side(self, scope: MatchingSideScope) -> tuple[MatchingTrack, ...]:
        """Return tracks with at least one in-scope location, ordered by TrackId."""
        ...


class MatchingUnitOfWorkProtocol(Protocol):
    """One read transaction used for both sides of the snapshot."""

    matching_reads: MatchingReadRepositoryProtocol

    async def __aenter__(self) -> Self: ...

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None: ...

    async def begin_read(self) -> None:
        """Start one explicit read transaction shared by both side queries."""
        ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


type MatchingUnitOfWorkFactory = Callable[[], MatchingUnitOfWorkProtocol]


class MatchingRuleProtocol(Protocol):
    """Pure indexed rule; it yields at most one candidate per track pair."""

    def match(
        self,
        local_tracks: tuple[MatchingTrack, ...],
        remote_tracks: tuple[MatchingTrack, ...],
        *,
        is_stopping: Callable[[], bool],
        on_checks: Callable[[int], None],
        limits: MatchingLimits,
    ) -> AsyncIterator[RuleCandidate]:
        """Yield deterministic candidates, checking cancellation inside buckets."""
        ...


class MatchingExecutorProtocol(Protocol):
    """Matching body consumed by the task manager; no transport is involved."""

    def prepare(
        self,
        local: DeviceEntry,
        remote: DeviceEntry,
        pair_id: str | None,
    ) -> MatchingPreparation:
        """Validate devices/pair/rules before any journal write."""
        ...

    async def execute(
        self,
        preparation: MatchingPreparation,
        *,
        task_id: TaskId,
        on_progress: Callable[[MatchingTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> MatchingOutcome:
        """Load one DB snapshot, run the CPU pipeline and return the transient report."""
        ...


MatchingProgress = MatchingTaskProgress
MatchingSummary = MatchingTaskSummary

__all__ = [
    "DEFAULT_MATCHING_LIMITS",
    "MATCHING_ALGORITHM_VERSION",
    "MAX_MATCHING_CANDIDATE_PAIRS",
    "MAX_MATCHING_RULE_CHECKS",
    "MAX_MATCHING_TRACKS_PER_SIDE",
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
    "MatchingSideScope",
    "MatchingSummary",
    "MatchingTrack",
    "MatchingUnitOfWorkFactory",
    "MatchingUnitOfWorkProtocol",
    "RuleCandidate",
    "ScoredCandidate",
    "TagsRuleSpec",
]
