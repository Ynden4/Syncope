"""Immutable application DTOs of the playlist sync slice.

The wire contract is mirrored by frozen, deeply immutable model objects. All
sequences are tuples, counters are strict non-negative integers, digests are
lowercase SHA-256 and every plan relationship is validated before a plan can be
sealed or executed.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import UUID

from syncope.application.dto.tasks import TaskId
from syncope.application.errors import ApplicationError
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.playlists.render import MAX_RENDER_BYTES
from syncope.domain.sync.models import FileEvidence
from syncope.domain.tracks.models import TrackId

if TYPE_CHECKING:
    from syncope.application.playlists.sync.discovery import DiscoveryReport

type DuplicateMode = Literal["off", "report", "remove"]
type PairMode = Literal["master", "bidirectional"]
type DuplicateEvidence = Literal["same_path", "full_sha256"]

_HEX64 = re.compile(r"[0-9a-f]{64}")
_PLAN_ID = re.compile(r"[0-9a-f]{32}")

ISSUE_CODES = frozenset(
    {
        "leader_out_of_scope",
        "playlist_ref_mismatch",
        "playlist_missing",
        "playlist_invalid",
        "entry_unresolved",
        "track_ambiguous",
        "track_missing",
        "target_collision",
        "unsupported_metadata",
        "output_limit",
        "duplicate_check_partial",
        "duplicate_unverified",
        "discovery_limit",
        "playlist_plan_stale",
        "playlist_plan_invalid",
        "replace_unavailable",
        "playlist_publish_failed",
        "playlist_publish_uncertain",
        "playlist_executor_lost",
        "playlist_postcheck_failed",
        "playlist_backup_invalid",
        "plan_limit",
    }
)

MAX_PLAN_PAIRS = 128


class PlaylistSyncError(ApplicationError):
    """Root error of the playlist sync slice."""


class InvalidPlaylistSyncPlanError(PlaylistSyncError):
    """A plan or one of its parts violates the sealed contract."""


class PlaylistSyncPlanNotFoundError(PlaylistSyncError):
    """No usable sealed playlist sync plan exists for the requested id."""


class PlaylistSyncPlanConsumedError(PlaylistSyncError):
    """The sealed playlist sync plan is already claimed by an apply task."""


class PlaylistPlanStaleError(PlaylistSyncError):
    """The live configuration or bytes no longer match the stored plan."""


class PlaylistPlanInvalidError(PlaylistSyncError):
    """A stored plan artifact is corrupt, tampered or unusable."""


class PlaylistPublishRejected(PlaylistSyncError):  # noqa: N818 - contract name
    """Publication is proven not to have been dispatched or to have replaced nothing."""


class PlaylistPublishUncertain(PlaylistSyncError):  # noqa: N818 - contract name
    """Publication may have happened; the outcome cannot be proven."""


def _require_digest(value: object, name: str, *, allow_none: bool = False) -> str | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or _HEX64.fullmatch(value) is None:
        raise InvalidPlaylistSyncPlanError(f"{name} must be a lowercase SHA-256 digest")
    return value


def _require_counter(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        raise InvalidPlaylistSyncPlanError(f"{name} must be a non-negative integer")
    return value


def _require_positive_line(value: object, name: str) -> int:
    if type(value) is not int or value < 1:
        raise InvalidPlaylistSyncPlanError(f"{name} must be a positive integer")
    return value


def _require_no_control(value: str, name: str) -> None:
    if any(ord(char) < 32 for char in value):
        raise InvalidPlaylistSyncPlanError(f"{name} contains control characters")


@dataclass(frozen=True, slots=True)
class TrackOccurrence:
    """One ordered path occurrence in a current playlist copy."""

    location: DeviceLocation
    track_id: TrackId
    line: int
    extinf: str | None = None

    def __post_init__(self) -> None:
        if type(self.location) is not DeviceLocation:
            raise InvalidPlaylistSyncPlanError("an occurrence requires a device location")
        if type(self.track_id) is not TrackId:
            raise InvalidPlaylistSyncPlanError("an occurrence requires a catalog track id")
        _require_positive_line(self.line, "occurrence line")
        if self.extinf is not None:
            if not isinstance(self.extinf, str) or not self.extinf.lstrip(" \t").startswith("#EXTINF:"):
                raise InvalidPlaylistSyncPlanError("occurrence EXTINF must be a literal #EXTINF: line")
            _require_no_control(self.extinf, "occurrence EXTINF")


@dataclass(frozen=True, slots=True)
class DuplicateOccurrence:
    """One later occurrence linked to an earlier kept occurrence."""

    kept_position: int
    duplicate_position: int
    evidence: DuplicateEvidence
    removed: bool
    device_id: DeviceId | None = None

    def __post_init__(self) -> None:
        _require_counter(self.kept_position, "kept position")
        _require_counter(self.duplicate_position, "duplicate position")
        if self.duplicate_position <= self.kept_position:
            raise InvalidPlaylistSyncPlanError("a duplicate must follow its kept occurrence")
        if self.evidence not in ("same_path", "full_sha256"):
            raise InvalidPlaylistSyncPlanError("duplicate evidence is unknown")
        if type(self.removed) is not bool:
            raise InvalidPlaylistSyncPlanError("duplicate removal flag must be a boolean")
        if self.device_id is not None and type(self.device_id) is not DeviceId:
            raise InvalidPlaylistSyncPlanError("duplicate device id must be a DeviceId or None")


@dataclass(frozen=True, slots=True)
class AudioGuard:
    """Exact facts of an audio file referenced by a planned playlist."""

    fact: FileEvidence
    track_id: TrackId

    def __post_init__(self) -> None:
        if type(self.fact) is not FileEvidence:
            raise InvalidPlaylistSyncPlanError("an audio guard requires exact file evidence")
        if type(self.track_id) is not TrackId:
            raise InvalidPlaylistSyncPlanError("an audio guard requires a catalog track id")


@dataclass(frozen=True, slots=True)
class Issue:
    """One pair-local or plan-local blocker or informational finding."""

    code: str
    device_id: DeviceId | None
    line: int | None
    blocking: bool

    def __post_init__(self) -> None:
        if not isinstance(self.code, str) or self.code not in ISSUE_CODES:
            raise InvalidPlaylistSyncPlanError(f"unknown playlist sync issue code: {self.code!r}")
        if self.device_id is not None and type(self.device_id) is not DeviceId:
            raise InvalidPlaylistSyncPlanError("issue device id must be a DeviceId or None")
        if self.line is not None:
            _require_positive_line(self.line, "issue line")
        if type(self.blocking) is not bool:
            raise InvalidPlaylistSyncPlanError("issue blocking flag must be a boolean")


@dataclass(frozen=True, slots=True)
class FrozenPairPlan:
    """One playlist pair with its sealed facts, issues and duplicate report."""

    pair_id: str
    mode: PairMode
    leader_device_id: DeviceId | None
    left: FileEvidence | None
    right: FileEvidence | None
    left_duplicates: DuplicateMode
    right_duplicates: DuplicateMode
    audio_guards: tuple[AudioGuard, ...] = ()
    issues: tuple[Issue, ...] = ()
    duplicates: tuple[DuplicateOccurrence, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.pair_id, str) or not self.pair_id.strip():
            raise InvalidPlaylistSyncPlanError("pair id must be a non-empty string")
        if self.mode not in ("master", "bidirectional"):
            raise InvalidPlaylistSyncPlanError("pair mode is unknown")
        if self.mode == "master":
            if self.leader_device_id is None:
                raise InvalidPlaylistSyncPlanError("a master pair requires a leader device")
        elif self.leader_device_id is not None:
            raise InvalidPlaylistSyncPlanError("a bidirectional pair has no leader device")
        if self.leader_device_id is not None and type(self.leader_device_id) is not DeviceId:
            raise InvalidPlaylistSyncPlanError("leader device id must be a DeviceId or None")
        for name, fact in (("left", self.left), ("right", self.right)):
            if fact is not None:
                if type(fact) is not FileEvidence:
                    raise InvalidPlaylistSyncPlanError(f"{name} facts must be FileEvidence or None")
                if fact.sha256 is None:
                    raise InvalidPlaylistSyncPlanError(f"{name} playlist facts require a full digest")
        for name, mode in (("left", self.left_duplicates), ("right", self.right_duplicates)):
            if mode not in ("off", "report", "remove"):
                raise InvalidPlaylistSyncPlanError(f"{name} duplicate mode is unknown")
        object.__setattr__(self, "audio_guards", tuple(self.audio_guards))
        object.__setattr__(self, "issues", tuple(self.issues))
        object.__setattr__(self, "duplicates", tuple(self.duplicates))
        for guard in self.audio_guards:
            if type(guard) is not AudioGuard:
                raise InvalidPlaylistSyncPlanError("audio guards must be AudioGuard instances")
        for issue in self.issues:
            if type(issue) is not Issue:
                raise InvalidPlaylistSyncPlanError("issues must be Issue instances")
        for duplicate in self.duplicates:
            if type(duplicate) is not DuplicateOccurrence:
                raise InvalidPlaylistSyncPlanError("duplicates must be DuplicateOccurrence instances")

    @property
    def blocking(self) -> bool:
        return any(issue.blocking for issue in self.issues)


@dataclass(frozen=True, slots=True)
class PlaylistWrite:
    """One planned replacement of a current playlist file."""

    pair_id: str
    target: FileEvidence
    output_utf8: str
    output_sha256: str
    entries_before: int
    entries_after: int
    merge_removed: int
    duplicates_removed: int

    def __post_init__(self) -> None:
        if not isinstance(self.pair_id, str) or not self.pair_id.strip():
            raise InvalidPlaylistSyncPlanError("write pair id must be a non-empty string")
        if type(self.target) is not FileEvidence or self.target.sha256 is None:
            raise InvalidPlaylistSyncPlanError("a write target requires exact facts with a digest")
        if not isinstance(self.output_utf8, str):
            raise InvalidPlaylistSyncPlanError("write output must be text")
        if any(ord(char) < 32 and char != "\n" for char in self.output_utf8):
            raise InvalidPlaylistSyncPlanError("write output contains unsupported control characters")
        expected = hashlib.sha256(self.output_utf8.encode("utf-8")).hexdigest()
        if self.output_sha256 != expected:
            raise InvalidPlaylistSyncPlanError("write output digest does not match the rendered bytes")
        for name, value in (
            ("entries_before", self.entries_before),
            ("entries_after", self.entries_after),
            ("merge_removed", self.merge_removed),
            ("duplicates_removed", self.duplicates_removed),
        ):
            _require_counter(value, name)


@dataclass(frozen=True, slots=True)
class FrozenPlaylistPlan:
    """The complete immutable plan of one playlist sync planning run."""

    plan_id: str
    created_at: datetime
    left_device_id: DeviceId
    right_device_id: DeviceId
    requested_pair_id: str | None
    config_fingerprint: str
    pairs: tuple[FrozenPairPlan, ...] = ()
    writes: tuple[PlaylistWrite, ...] = ()
    schema_version: Literal[1] = 1
    algorithm_version: Literal[1] = 1

    def __post_init__(self) -> None:
        if not isinstance(self.plan_id, str) or _PLAN_ID.fullmatch(self.plan_id) is None:
            raise InvalidPlaylistSyncPlanError("plan id must be a lowercase UUID4 hex string")
        try:
            parsed = UUID(hex=self.plan_id)
        except ValueError as exc:
            raise InvalidPlaylistSyncPlanError("plan id must be a lowercase UUID4 hex string") from exc
        if parsed.version != 4 or parsed.hex != self.plan_id:
            raise InvalidPlaylistSyncPlanError("plan id must be a lowercase UUID4 hex string")
        if not isinstance(self.created_at, datetime) or self.created_at.utcoffset() is None:
            raise InvalidPlaylistSyncPlanError("plan creation time must be timezone-aware")
        object.__setattr__(self, "created_at", self.created_at.astimezone(UTC))
        if type(self.left_device_id) is not DeviceId or type(self.right_device_id) is not DeviceId:
            raise InvalidPlaylistSyncPlanError("plan devices must be DeviceId instances")
        if self.left_device_id == self.right_device_id:
            raise InvalidPlaylistSyncPlanError("a plan requires two distinct devices")
        if self.requested_pair_id is not None and (
            not isinstance(self.requested_pair_id, str) or not self.requested_pair_id.strip()
        ):
            raise InvalidPlaylistSyncPlanError("requested pair id must be a non-empty string or None")
        _require_digest(self.config_fingerprint, "config fingerprint")
        if self.schema_version != 1 or self.algorithm_version != 1:
            raise InvalidPlaylistSyncPlanError("unsupported plan version")
        object.__setattr__(self, "pairs", tuple(self.pairs))
        object.__setattr__(self, "writes", tuple(self.writes))
        if len(self.pairs) > MAX_PLAN_PAIRS:
            raise InvalidPlaylistSyncPlanError(f"a plan may contain at most {MAX_PLAN_PAIRS} pairs")

        pair_by_id: dict[str, FrozenPairPlan] = {}
        for pair in self.pairs:
            if type(pair) is not FrozenPairPlan:
                raise InvalidPlaylistSyncPlanError("plan pairs must be FrozenPairPlan instances")
            if pair.pair_id in pair_by_id:
                raise InvalidPlaylistSyncPlanError("plan pair ids must be unique")
            pair_by_id[pair.pair_id] = pair
            for name, fact, expected in (
                ("left", pair.left, self.left_device_id),
                ("right", pair.right, self.right_device_id),
            ):
                if fact is not None and fact.location.device_id != expected:
                    raise InvalidPlaylistSyncPlanError(f"pair {name} facts belong to another device")
            if pair.leader_device_id is not None and pair.leader_device_id not in (
                self.left_device_id,
                self.right_device_id,
            ):
                raise InvalidPlaylistSyncPlanError("pair leader is not one of the plan devices")

        if self.requested_pair_id is not None and self.requested_pair_id not in pair_by_id:
            raise InvalidPlaylistSyncPlanError("requested pair is absent from the plan")

        targets: set[tuple[str, str]] = set()
        for write in self.writes:
            if type(write) is not PlaylistWrite:
                raise InvalidPlaylistSyncPlanError("plan writes must be PlaylistWrite instances")
            target_pair = pair_by_id.get(write.pair_id)
            if target_pair is None:
                raise InvalidPlaylistSyncPlanError("a write references an unknown pair")
            if target_pair.blocking:
                raise InvalidPlaylistSyncPlanError("a blocked pair cannot have a write")
            key = (write.target.location.device_id.value, location_keys(write.target.location).path_key)
            if key in targets:
                raise InvalidPlaylistSyncPlanError("a write target must not be repeated")
            targets.add(key)
            if not any(
                fact is not None and fact.location == write.target.location and fact.sha256 == write.target.sha256
                for fact in (target_pair.left, target_pair.right)
            ):
                raise InvalidPlaylistSyncPlanError("a write target must be one of the pair's proven copies")


@dataclass(frozen=True, slots=True)
class PlaylistReplaceRequest:
    """One guarded replacement request passed to a transport publisher."""

    location: DeviceLocation
    expected: FilePrecondition
    original_sha256: str
    output: bytes
    output_sha256: str

    def __post_init__(self) -> None:
        if type(self.location) is not DeviceLocation:
            raise InvalidPlaylistSyncPlanError("a replacement requires a device location")
        if type(self.expected) is not FilePrecondition:
            raise InvalidPlaylistSyncPlanError("a replacement requires a file precondition")
        _require_digest(self.original_sha256, "original digest")
        if not isinstance(self.output, bytes) or not self.output:
            raise InvalidPlaylistSyncPlanError("replacement output must be non-empty bytes")
        if len(self.output) > MAX_RENDER_BYTES:
            raise InvalidPlaylistSyncPlanError("replacement output exceeds the playlist byte limit")
        _require_digest(self.output_sha256, "output digest")
        if hashlib.sha256(self.output).hexdigest() != self.output_sha256:
            raise InvalidPlaylistSyncPlanError("replacement output digest does not match the bytes")


class PlaylistPublisherProtocol(Protocol):
    """Narrow application port for an atomic guarded playlist replacement."""

    async def supports(self, location: DeviceLocation) -> bool:
        """Report whether this backend can replace the exact name without a copy fallback."""
        ...

    async def replace(self, request: PlaylistReplaceRequest) -> None:
        """Replace the target or raise a typed rejection/uncertainty error."""
        ...


__all__ = [
    "ISSUE_CODES",
    "MAX_PLAN_PAIRS",
    "AudioGuard",
    "DuplicateEvidence",
    "DuplicateMode",
    "DuplicateOccurrence",
    "FrozenPairPlan",
    "FrozenPlaylistPlan",
    "InvalidPlaylistSyncPlanError",
    "Issue",
    "PairMode",
    "PlaylistPlanInvalidError",
    "PlaylistPlanStaleError",
    "PlaylistPublishRejected",
    "PlaylistPublishUncertain",
    "PlaylistPublisherProtocol",
    "PlaylistReplaceRequest",
    "PlaylistSyncError",
    "PlaylistWrite",
    "TrackOccurrence",
]


class PlaylistPlanLimitError(PlaylistSyncError):
    """A whole-plan input or output cap would be exceeded."""


class PlaylistSyncStepState(StrEnum):
    """Durable per-write execution state."""

    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


class PlaylistSyncObservation(StrEnum):
    """Read-only inspection result of one write step."""

    ORIGINAL = "original"
    PUBLISHED = "published"
    DIVERGENT = "divergent"
    ABSENT = "absent"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class StoredPlaylistSyncPlan:
    """A decoded plan plus its planning and apply task links."""

    plan_task_id: TaskId
    apply_task_id: TaskId | None
    plan: FrozenPlaylistPlan


@dataclass(frozen=True, slots=True)
class PlaylistSyncStepRecord:
    """One ordered durable write step."""

    action_index: int
    state: PlaylistSyncStepState
    code: str | None
    observation: PlaylistSyncObservation | None
    backup_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class PlaylistSyncGuardRecord:
    """One exact audio guard stored for a plan write."""

    action_index: int
    fact: FileEvidence
    track_id: TrackId


@dataclass(frozen=True, slots=True)
class PlaylistSyncDuplicateRecord:
    """One duplicate row stored for a plan pair."""

    device_id: DeviceId
    kept_position: int
    duplicate_position: int
    evidence: DuplicateEvidence
    removed: bool


@dataclass(frozen=True, slots=True)
class PlaylistSyncIssueRecord:
    """One issue row stored for a plan pair."""

    code: str
    device_id: DeviceId | None
    line: int | None
    blocking: bool


class PlaylistSyncRepositoryProtocol(Protocol):
    """Durable plan ledger used by planning, apply and recovery."""

    async def save(self, plan_task_id: TaskId, plan: FrozenPlaylistPlan) -> None: ...

    async def save_discovery_report(self, task_id: TaskId, report: DiscoveryReport) -> None: ...

    async def get_discovery_report(self, task_id: TaskId) -> DiscoveryReport | None: ...

    async def get(self, plan_id: str) -> StoredPlaylistSyncPlan | None: ...

    async def get_by_apply_task(self, apply_task_id: TaskId) -> StoredPlaylistSyncPlan | None: ...

    async def claim(self, plan_id: str, apply_task_id: TaskId, action_count: int | None = None) -> bool: ...

    async def start(self, plan_id: str, index: int, original: bytes, digest: str) -> None: ...

    async def finish(
        self,
        plan_id: str,
        index: int,
        state: PlaylistSyncStepState,
        code: str | None,
    ) -> None: ...

    async def get_backup(self, plan_id: str, index: int) -> bytes | None: ...
    async def transition_step(
        self,
        plan_id: str,
        index: int,
        expected: PlaylistSyncStepState,
        updated: PlaylistSyncStepState,
        code: str | None = None,
    ) -> None: ...

    async def list_steps(self, plan_id: str) -> tuple[PlaylistSyncStepRecord, ...]: ...

    async def steps(self, plan_id: str) -> tuple[PlaylistSyncStepRecord, ...]: ...

    async def observe(
        self,
        plan_id: str,
        index: int,
        observation: PlaylistSyncObservation,
    ) -> None: ...
    async def record_observation(
        self,
        plan_id: str,
        index: int,
        observation: PlaylistSyncObservation,
    ) -> None: ...

    async def list_audio_guards(self, plan_id: str) -> tuple[PlaylistSyncGuardRecord, ...]: ...

    async def list_duplicates(self, plan_id: str) -> tuple[PlaylistSyncDuplicateRecord, ...]: ...

    async def list_issues(self, plan_id: str) -> tuple[PlaylistSyncIssueRecord, ...]: ...

    async def recover_apply(self, apply_task_id: TaskId, code: str) -> None: ...

    async def clear(self, plan_id: str) -> None: ...
