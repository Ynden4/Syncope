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
from types import MappingProxyType
from typing import Literal, Protocol
from uuid import UUID

from syncope.application.dto.tasks import TaskId
from syncope.application.errors import ApplicationError
from syncope.config.pairs import (
    PlaylistMatchKind,
    PlaylistPairConfig,
    PlaylistPairSource,
    infer_device_kind,
)
from syncope.domain.devices.models import DeviceId, DeviceKind, DeviceRoot, RootRole, device_path
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.playlists.publish import (
    InvalidPlaylistPublishRequestError,
    PlaylistPublishRejected,
    PlaylistPublishUncertain,
)
from syncope.domain.playlists.publish import (
    PlaylistReplaceRequest as DomainPlaylistReplaceRequest,
)
from syncope.domain.sync.models import FileEvidence
from syncope.domain.tracks.models import TrackId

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
        "playlist_create_wrong_direction",
        "playlist_create_no_target",
        "playlist_create_ambiguous",
        "playlist_create_incomplete",
        "create_unavailable",
        "create_uncertain",
        "playlist_link_unsaved",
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
    """Exact facts of an audio file referenced by a planned playlist.

    A projected guard refers to a target location that a catalog COPY of the
    same run will create. It is sealed from the COPY preconditions, has no
    catalog owner yet, and is verified against the durable copy journal.
    """

    fact: FileEvidence
    track_id: TrackId
    projected: bool = False

    def __post_init__(self) -> None:
        if type(self.fact) is not FileEvidence:
            raise InvalidPlaylistSyncPlanError("an audio guard requires exact file evidence")
        if type(self.track_id) is not TrackId:
            raise InvalidPlaylistSyncPlanError("an audio guard requires a catalog track id")
        if type(self.projected) is not bool:
            raise InvalidPlaylistSyncPlanError("an audio guard projection flag must be a boolean")


@dataclass(frozen=True, slots=True)
class ProjectedCopy:
    """One catalog COPY that a playlist plan may reference before it runs."""

    track_id: TrackId
    target: DeviceLocation
    expected_size: int
    expected_modified_at: datetime
    expected_sha256: str | None = None

    def __post_init__(self) -> None:
        if type(self.track_id) is not TrackId:
            raise InvalidPlaylistSyncPlanError("a projected copy requires a catalog track id")
        if type(self.target) is not DeviceLocation:
            raise InvalidPlaylistSyncPlanError("a projected copy requires a target location")
        if type(self.expected_size) is not int or self.expected_size < 0:
            raise InvalidPlaylistSyncPlanError("a projected copy requires non-negative size")
        if not isinstance(self.expected_modified_at, datetime) or self.expected_modified_at.utcoffset() is None:
            raise InvalidPlaylistSyncPlanError("a projected copy requires a timezone-aware timestamp")
        object.__setattr__(self, "expected_modified_at", self.expected_modified_at.astimezone(UTC))
        if self.expected_sha256 is not None and (
            not isinstance(self.expected_sha256, str) or _HEX64.fullmatch(self.expected_sha256) is None
        ):
            raise InvalidPlaylistSyncPlanError("a projected copy digest must be lowercase SHA-256 or None")

    @property
    def location_key(self) -> tuple[str, str]:
        return self.target.device_id.value, location_keys(self.target).path_key


@dataclass(frozen=True, slots=True)
class CopyProjection:
    """Future COPY targets keyed by catalog track and destination device."""

    copies: tuple[ProjectedCopy, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "copies", tuple(self.copies))
        keys: set[tuple[str, str]] = set()
        track_devices: set[tuple[str, str]] = set()
        for copy in self.copies:
            if type(copy) is not ProjectedCopy:
                raise InvalidPlaylistSyncPlanError("a copy projection contains a non-projected copy")
            if copy.location_key in keys:
                raise InvalidPlaylistSyncPlanError("a copy projection target must be unique")
            keys.add(copy.location_key)
            identity = (copy.track_id.value, copy.target.device_id.value)
            if identity in track_devices:
                raise InvalidPlaylistSyncPlanError("a track can have at most one projected copy per device")
            track_devices.add(identity)

    def for_track(self, track_id: TrackId, device_id: DeviceId) -> ProjectedCopy | None:
        """The future copy of one track onto one destination device."""
        return next(
            (copy for copy in self.copies if copy.track_id == track_id and copy.target.device_id == device_id),
            None,
        )

    @property
    def empty(self) -> bool:
        return not self.copies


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

    @property
    def source_copy(self) -> FileEvidence | None:
        """The sole proven existing copy of a not-yet-created pair."""
        if self.left is None and self.right is None:
            return None
        if self.left is not None and self.right is not None:
            return None
        return self.left if self.left is not None else self.right


class PlaylistWriteKind(StrEnum):
    """Whether a write replaces a proven file or creates an absent playlist."""

    REPLACE = "replace"
    CREATE = "create"


@dataclass(frozen=True, slots=True)
class MissingPlaylistTarget:
    """The expected absent destination of one created playlist."""

    location: DeviceLocation
    root: DeviceRoot

    def __post_init__(self) -> None:
        if type(self.location) is not DeviceLocation:
            raise InvalidPlaylistSyncPlanError("a create target requires a device location")
        if type(self.root) is not DeviceRoot:
            raise InvalidPlaylistSyncPlanError("a create target requires a playlist root")
        if RootRole.PLAYLISTS not in self.root.roles:
            raise InvalidPlaylistSyncPlanError("a create target root must have the playlists role")
        kind = infer_device_kind(self.root.raw)
        location = device_path(kind, self.location.raw_path)
        root = device_path(kind, self.root.raw)
        if not location.is_absolute() or not root.is_absolute():
            raise InvalidPlaylistSyncPlanError("a create target must use absolute paths")
        if location == root or not location.is_relative_to(root):
            raise InvalidPlaylistSyncPlanError("a create target must be strictly below its playlist root")


@dataclass(frozen=True, slots=True)
class CreatedPairLink:
    """The exact playlist pair record a create must persist after publishing."""

    expected: PlaylistPairConfig | None
    desired: PlaylistPairConfig

    def __post_init__(self) -> None:
        if self.expected is not None and type(self.expected) is not PlaylistPairConfig:
            raise InvalidPlaylistSyncPlanError("a created link expected ref must be a playlist pair")
        if type(self.desired) is not PlaylistPairConfig:
            raise InvalidPlaylistSyncPlanError("a created link desired ref must be a playlist pair")
        object.__setattr__(self, "expected", None if self.expected is None else _freeze_pair_config(self.expected))
        object.__setattr__(self, "desired", _freeze_pair_config(self.desired))
        if self.expected is not None and self.expected.id != self.desired.id:
            raise InvalidPlaylistSyncPlanError("a created link cannot change its pair id")
        if self.expected is None:
            if self.desired.source is not PlaylistPairSource.AUTO:
                raise InvalidPlaylistSyncPlanError("a new created pair must be an auto pair")
            if self.desired.matched_by is not PlaylistMatchKind.CREATED:
                raise InvalidPlaylistSyncPlanError("a new created pair must use matched_by=created")
            if self.desired.confidence is not None:
                raise InvalidPlaylistSyncPlanError("a created pair must not claim a confidence")
            if len(self.desired.refs) < 2:
                raise InvalidPlaylistSyncPlanError("a new created pair requires at least two refs")
        elif self.expected is not None:
            for name in ("source", "matched_by", "confidence", "master", "enabled", "name"):
                if getattr(self.expected, name) != getattr(self.desired, name):
                    raise InvalidPlaylistSyncPlanError(f"a created link cannot change pair {name}")
            missing = set(self.expected.refs) - set(self.desired.refs)
            if missing:
                raise InvalidPlaylistSyncPlanError("a created link cannot drop existing refs")
            for device_id, ref in self.expected.refs.items():
                if self.desired.refs[device_id] != ref:
                    raise InvalidPlaylistSyncPlanError("a created link cannot rewrite an existing ref")
        keys: set[tuple[str, str]] = set()
        for device_id, ref in self.desired.refs.items():
            kind = infer_device_kind(ref.path)
            key = (
                device_id,
                str(device_path(kind, ref.path)).casefold()
                if kind is DeviceKind.WINDOWS
                else str(device_path(kind, ref.path)),
            )
            if key in keys:
                raise InvalidPlaylistSyncPlanError("created pair refs must be unique per device")
            keys.add(key)


def _freeze_pair_config(pair: PlaylistPairConfig) -> PlaylistPairConfig:
    """Return a canonical deep copy whose refs mapping cannot be mutated."""
    frozen = pair.model_copy(deep=True)
    object.__setattr__(frozen, "refs", MappingProxyType(dict(frozen.refs)))
    return frozen


@dataclass(frozen=True, slots=True)
class PlaylistWrite:
    """One planned replacement or creation of a playlist file."""

    pair_id: str
    target: FileEvidence | MissingPlaylistTarget
    output_utf8: str
    output_sha256: str
    entries_before: int
    entries_after: int
    merge_removed: int
    duplicates_removed: int
    kind: PlaylistWriteKind = PlaylistWriteKind.REPLACE
    link: CreatedPairLink | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.pair_id, str) or not self.pair_id.strip():
            raise InvalidPlaylistSyncPlanError("write pair id must be a non-empty string")
        if not isinstance(self.kind, PlaylistWriteKind):
            raise InvalidPlaylistSyncPlanError("write kind must be a PlaylistWriteKind")
        if self.kind is PlaylistWriteKind.REPLACE:
            if type(self.target) is not FileEvidence or self.target.sha256 is None:
                raise InvalidPlaylistSyncPlanError("a replace target requires exact facts with a digest")
            if self.link is not None:
                raise InvalidPlaylistSyncPlanError("a replace write cannot persist a created pair link")
        else:
            if type(self.target) is not MissingPlaylistTarget:
                raise InvalidPlaylistSyncPlanError("a create target requires an absent destination")
            if self.entries_before != 0:
                raise InvalidPlaylistSyncPlanError("a created playlist starts with no entries")
            if self.merge_removed != 0:
                raise InvalidPlaylistSyncPlanError("a created playlist cannot remove merged entries")
            if self.link is not None:
                if self.link.desired.id != self.pair_id:
                    raise InvalidPlaylistSyncPlanError("a create write link must name the same pair")
                missing_device = self.target.location.device_id
                if missing_device.value not in self.link.desired.refs:
                    raise InvalidPlaylistSyncPlanError("a create write link must reference its destination device")
                desired_ref = self.link.desired.refs[missing_device.value]
                if desired_ref.path != self.target.location.raw_path:
                    raise InvalidPlaylistSyncPlanError("a create write link path must be the created destination")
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
    schema_version: Literal[1, 2, 3] = 2
    algorithm_version: Literal[1, 2, 3] = 2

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
        if (self.schema_version, self.algorithm_version) not in ((1, 1), (2, 2), (3, 3)):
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
            if self.schema_version < 3 and any(guard.projected for guard in pair.audio_guards):
                raise InvalidPlaylistSyncPlanError("only schema v3 plans may contain projected audio guards")

        if self.requested_pair_id is not None and self.requested_pair_id not in pair_by_id:
            raise InvalidPlaylistSyncPlanError("requested pair is absent from the plan")

        targets: set[tuple[str, str]] = set()
        created_pairs: set[str] = set()
        for write in self.writes:
            if type(write) is not PlaylistWrite:
                raise InvalidPlaylistSyncPlanError("plan writes must be PlaylistWrite instances")
            target_pair = pair_by_id.get(write.pair_id)
            if target_pair is None:
                raise InvalidPlaylistSyncPlanError("a write references an unknown pair")
            if target_pair.blocking:
                raise InvalidPlaylistSyncPlanError("a blocked pair cannot have a write")
            target_location = write.target.location
            key = (target_location.device_id.value, location_keys(target_location).path_key)
            if key in targets:
                raise InvalidPlaylistSyncPlanError("a write target must not be repeated")
            targets.add(key)
            if self.schema_version == 1 and write.kind is not PlaylistWriteKind.REPLACE:
                raise InvalidPlaylistSyncPlanError("a schema v1 plan can only contain replacements")
            if write.kind is PlaylistWriteKind.REPLACE:
                target_digest = write.target.sha256 if isinstance(write.target, FileEvidence) else None
                if not any(
                    fact is not None and fact.location == target_location and fact.sha256 == target_digest
                    for fact in (target_pair.left, target_pair.right)
                ):
                    raise InvalidPlaylistSyncPlanError("a write target must be one of the pair's proven copies")
                continue
            if write.pair_id in created_pairs:
                raise InvalidPlaylistSyncPlanError("a pair may have at most one created playlist")
            created_pairs.add(write.pair_id)
            if type(write.target) is not MissingPlaylistTarget:
                raise InvalidPlaylistSyncPlanError("a create target must be an absent destination")
            missing_side = None
            if target_pair.left is None:
                missing_side = self.left_device_id
            if target_pair.right is None:
                missing_side = self.right_device_id
            if (target_pair.left is None) == (target_pair.right is None):
                raise InvalidPlaylistSyncPlanError("a created pair requires exactly one existing copy")
            if target_location.device_id != missing_side:
                raise InvalidPlaylistSyncPlanError("a created playlist has the wrong destination device")
            existing = target_pair.source_copy
            existing_device = self.left_device_id if target_pair.left is not None else self.right_device_id
            if existing is None:
                raise InvalidPlaylistSyncPlanError("a created pair has no existing source copy")
            if target_pair.mode == "master" and target_pair.leader_device_id != existing_device:
                raise InvalidPlaylistSyncPlanError("a created playlist must be the follower of its master")
            if write.link is not None:
                if write.link.desired.id != write.pair_id:
                    raise InvalidPlaylistSyncPlanError("a created link belongs to another pair")
                if target_location.device_id.value not in write.link.desired.refs:
                    raise InvalidPlaylistSyncPlanError("a created link omits the destination reference")
                if write.link.desired.refs[target_location.device_id.value].path != target_location.raw_path:
                    raise InvalidPlaylistSyncPlanError("a created link path does not match the destination")
                source_ref = write.link.desired.refs.get(existing_device.value)
                if (
                    source_ref is None
                    or location_keys(DeviceLocation(device_id=existing_device, raw_path=source_ref.path)).path_key
                    != location_keys(existing.location).path_key
                ):
                    raise InvalidPlaylistSyncPlanError("a created link does not prove the existing source copy")


@dataclass(frozen=True, slots=True)
class PlaylistReplaceRequest(DomainPlaylistReplaceRequest):
    """Application-facing alias that preserves the historical validation error type."""

    def __post_init__(self) -> None:
        try:
            DomainPlaylistReplaceRequest.__post_init__(self)
        except InvalidPlaylistPublishRequestError as exc:
            raise InvalidPlaylistSyncPlanError(str(exc)) from exc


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
    "CopyProjection",
    "CreatedPairLink",
    "DuplicateEvidence",
    "DuplicateMode",
    "DuplicateOccurrence",
    "FrozenPairPlan",
    "FrozenPlaylistPlan",
    "InvalidPlaylistSyncPlanError",
    "Issue",
    "MissingPlaylistTarget",
    "PairMode",
    "PlaylistPlanInvalidError",
    "PlaylistPlanStaleError",
    "PlaylistPublishRejected",
    "PlaylistPublishUncertain",
    "PlaylistPublisherProtocol",
    "PlaylistReplaceRequest",
    "PlaylistSyncError",
    "PlaylistWrite",
    "PlaylistWriteKind",
    "ProjectedCopy",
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

    async def get(self, plan_id: str) -> StoredPlaylistSyncPlan | None: ...

    async def get_for_apply(self, plan_id: str) -> StoredPlaylistSyncPlan | None: ...

    async def get_by_apply_task(self, apply_task_id: TaskId) -> StoredPlaylistSyncPlan | None: ...

    async def claim(self, plan_id: str, apply_task_id: TaskId, action_count: int | None = None) -> bool: ...

    async def claim_for_full_sync(
        self,
        plan_id: str,
        apply_task_id: TaskId,
        action_count: int | None = None,
    ) -> bool: ...

    async def start(
        self,
        plan_id: str,
        index: int,
        original: bytes | None,
        digest: str | None,
    ) -> None: ...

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
