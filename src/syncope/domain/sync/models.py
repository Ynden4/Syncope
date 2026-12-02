"""Domain models for synchronization planning (ADR-0010, ADR-0030).

Two projections live here deliberately:

* `SyncPlan` is the legacy mutable planning result kept for existing callers
  and tests. It is never accepted by the durable plan repository or executor.
* `FrozenSyncPlan` is the sealed, versioned projection. It carries the exact
  scope, fingerprints and report sections that a persisted dry plan needs.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import PurePath, PureWindowsPath
from typing import Literal

from syncope.domain.devices.models import (
    Device,
    DeviceId,
    DeviceKind,
    DeviceRoot,
    device_path,
    path_key,
)
from syncope.domain.paths.models import CanonicalPath, DeviceLocation
from syncope.domain.paths.normalize import to_canonical
from syncope.domain.sync.errors import InvalidSyncActionError

ScopeMode = Literal["all", "slot", "pair"]
EvidenceState = Literal["present", "absent", "unknown"]
SyncConflictReason = Literal[
    "missing_peer_scope",
    "missing_target_root",
    "mirror_mismatch",
    "case_collision",
    "flat_collision",
    "invalid_target",
    "target_collision",
    "occupied_target",
    "content_unverified",
    "absence_unproven",
    "target_unverified",
    "state_mismatch",
    "one_side_absent",
]
SyncConflictResolution = Literal["unresolved", "preferred_blocked"]
SyncDeleteProof = Literal["exact_locations", "recursive_names"]

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_SEALED_CONFLICT_REASONS = frozenset(
    {
        "missing_peer_scope",
        "missing_target_root",
        "mirror_mismatch",
        "case_collision",
        "flat_collision",
        "invalid_target",
        "target_collision",
        "occupied_target",
        "content_unverified",
        "absence_unproven",
        "target_unverified",
    }
)
_SEALED_RESOLUTIONS = frozenset({"unresolved", "preferred_blocked"})


class SyncTopology(StrEnum):
    """Which side leads the synchronization (ADR-0010)."""

    MASTER_ANDROID = "master_android"
    MASTER_PC = "master_pc"
    BIDIRECTIONAL = "bidirectional"


class FileStructureMode(StrEnum):
    """Target file layout (ADR-0010): flat or preserving the relative tree."""

    FLAT = "flat"
    PRESERVE_TREE = "preserve_tree"


class SyncActionKind(StrEnum):
    """What a single plan entry does with a file."""

    COPY = "copy"
    DELETE = "delete"
    SKIP = "skip"


@dataclass(frozen=True, slots=True)
class SyncAction:
    """Resolved operation: layout/config changes cannot redirect its targets.

    COPY never overwrites an existing target: the executor must create it
    exclusively. DELETE is a legacy domain value and is not executable by the
    sealed create-only slice. Preconditions describe the observation taken
    before execution; a COPY may not read a path that another action of the same
    plan creates. Adapters must recheck root containment and reject links at
    execution time.
    """

    kind: SyncActionKind
    path: CanonicalPath
    target: DeviceLocation
    source: DeviceLocation | None = None
    expected_size: int | None = None
    expected_modified_at: datetime | None = None
    expected_sha256: str | None = None

    def __post_init__(self) -> None:
        if type(self.kind) is not SyncActionKind:
            raise InvalidSyncActionError("invalid sync action kind")
        if type(self.path) is not CanonicalPath or type(self.target) is not DeviceLocation:
            raise InvalidSyncActionError("sync action requires a canonical path and target location")
        if not self.path.path.value.parts:
            raise InvalidSyncActionError("file action cannot operate on a library root")
        if self.source is not None and type(self.source) is not DeviceLocation:
            raise InvalidSyncActionError("sync action source must be a device location or None")
        if self.kind is SyncActionKind.COPY:
            if self.source is None:
                raise InvalidSyncActionError("copy action requires a source device")
            if self.source.device_id == self.target.device_id:
                raise InvalidSyncActionError("copy source and target must differ")
        elif self.source is not None:
            raise InvalidSyncActionError("only copy actions may have a source")
        if self.kind is not SyncActionKind.SKIP:
            if self.expected_size is None or self.expected_modified_at is None:
                raise InvalidSyncActionError("file operations require observed size and modification time")
            if type(self.expected_size) is not int or self.expected_size < 0:
                raise InvalidSyncActionError("invalid file preconditions")
            if not isinstance(self.expected_modified_at, datetime) or self.expected_modified_at.utcoffset() is None:
                raise InvalidSyncActionError("invalid file preconditions")
            object.__setattr__(self, "expected_modified_at", self.expected_modified_at.astimezone(UTC))
        elif self.expected_size is not None or self.expected_modified_at is not None:
            raise InvalidSyncActionError("skip actions must not carry file preconditions")
        if self.expected_sha256 is not None:
            if not isinstance(self.expected_sha256, str) or _HEX64.fullmatch(self.expected_sha256) is None:
                raise InvalidSyncActionError("expected content digest must be lowercase SHA-256")
            if self.kind is not SyncActionKind.COPY:
                raise InvalidSyncActionError("only copy actions may carry a content digest")


@dataclass(frozen=True, slots=True)
class FileEvidence:
    """One observed regular file with optional verified full-content digest."""

    location: DeviceLocation
    size: int
    modified_at: datetime
    sha256: str | None = None

    def __post_init__(self) -> None:
        if type(self.location) is not DeviceLocation:
            raise InvalidSyncActionError("file evidence requires a device location")
        if type(self.size) is not int or self.size < 0:
            raise InvalidSyncActionError("file evidence size must be a non-negative integer")
        if not isinstance(self.modified_at, datetime) or self.modified_at.utcoffset() is None:
            raise InvalidSyncActionError("file evidence timestamp must be timezone-aware")
        object.__setattr__(self, "modified_at", self.modified_at.astimezone(UTC))
        if self.sha256 is not None and (not isinstance(self.sha256, str) or _HEX64.fullmatch(self.sha256) is None):
            raise InvalidSyncActionError("file evidence digest must be lowercase SHA-256")


@dataclass(frozen=True, slots=True)
class SyncConflict:
    """A path present on both sides in incompatible states.

    Legacy projection fields (`left_location`, sizes, timestamps) stay available
    for existing callers. The sealed plan keeps the complete evidence tuples and
    a typed reason/resolution.
    """

    path: CanonicalPath
    left: DeviceId
    right: DeviceId
    left_location: DeviceLocation | None = None
    right_location: DeviceLocation | None = None
    left_size: int | None = None
    right_size: int | None = None
    left_modified_at: datetime | None = None
    right_modified_at: datetime | None = None
    reason: str = "state_mismatch"
    resolution: str = "unresolved"
    left_evidence: tuple[FileEvidence, ...] = ()
    right_evidence: tuple[FileEvidence, ...] = ()
    preferred_device_id: DeviceId | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.path, CanonicalPath)
            or not isinstance(self.left, DeviceId)
            or not isinstance(self.right, DeviceId)
        ):
            raise InvalidSyncActionError("invalid sync conflict identity")
        if self.left == self.right:
            raise InvalidSyncActionError("sync conflict sides must use different devices")
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise InvalidSyncActionError("sync conflict reason must not be empty")
        if not isinstance(self.resolution, str) or not self.resolution.strip():
            raise InvalidSyncActionError("sync conflict resolution must not be empty")
        for name, size_value in (("left_size", self.left_size), ("right_size", self.right_size)):
            if size_value is not None and (type(size_value) is not int or size_value < 0):
                raise InvalidSyncActionError(f"{name} must be a non-negative integer")
        for name, timestamp_value in (
            ("left_modified_at", self.left_modified_at),
            ("right_modified_at", self.right_modified_at),
        ):
            if timestamp_value is not None and (
                not isinstance(timestamp_value, datetime) or timestamp_value.utcoffset() is None
            ):
                raise InvalidSyncActionError(f"{name} must be timezone-aware")
            if timestamp_value is not None:
                object.__setattr__(self, name, timestamp_value.astimezone(UTC))
        object.__setattr__(self, "left_evidence", tuple(self.left_evidence))
        object.__setattr__(self, "right_evidence", tuple(self.right_evidence))
        for evidence in (*self.left_evidence, *self.right_evidence):
            if not isinstance(evidence, FileEvidence):
                raise InvalidSyncActionError("sync conflict evidence must be FileEvidence values")
        if self.preferred_device_id is not None and self.preferred_device_id not in (self.left, self.right):
            raise InvalidSyncActionError("a preferred conflict side must be one of the conflict devices")


@dataclass(frozen=True, slots=True)
class SyncSlotScope:
    """Selected roots of one library slot on both sides of one pair run."""

    slot: str
    left_roots: tuple[DeviceRoot, ...]
    right_roots: tuple[DeviceRoot, ...]
    left_target: DeviceRoot | None
    right_target: DeviceRoot | None

    def __post_init__(self) -> None:
        if not isinstance(self.slot, str) or not self.slot.strip():
            raise InvalidSyncActionError("slot scope requires a non-empty slot")
        object.__setattr__(self, "left_roots", tuple(self.left_roots))
        object.__setattr__(self, "right_roots", tuple(self.right_roots))
        for root in (*self.left_roots, *self.right_roots):
            if not isinstance(root, DeviceRoot) or root.slot != self.slot:
                raise InvalidSyncActionError("slot scope roots must belong to the scope slot")
        if self.left_target is not None and self.left_target not in self.left_roots:
            raise InvalidSyncActionError("left target must be one of the left scope roots")
        if self.right_target is not None and self.right_target not in self.right_roots:
            raise InvalidSyncActionError("right target must be one of the right scope roots")


@dataclass(frozen=True, slots=True)
class ResolvedSyncScope:
    """Frozen request scope: all slots, one slot or exactly one directory pair."""

    mode: ScopeMode
    slots: tuple[SyncSlotScope, ...]
    pair_id: str | None = None
    slot: str | None = None

    def __post_init__(self) -> None:
        if self.mode not in ("all", "slot", "pair"):
            raise InvalidSyncActionError("invalid sync scope mode")
        object.__setattr__(self, "slots", tuple(self.slots))
        if not self.slots:
            raise InvalidSyncActionError("sync scope must contain at least one slot")
        names = [item.slot for item in self.slots]
        if len(names) != len(set(names)):
            raise InvalidSyncActionError("sync scope must not repeat a slot")
        if self.mode == "pair":
            if not isinstance(self.pair_id, str) or not self.pair_id.strip():
                raise InvalidSyncActionError("pair scope requires a pair id")
            if self.slot is not None:
                raise InvalidSyncActionError("pair scope must not carry a slot")
        elif self.mode == "slot":
            if not isinstance(self.slot, str) or not self.slot.strip():
                raise InvalidSyncActionError("slot scope requires a slot")
            if self.pair_id is not None:
                raise InvalidSyncActionError("slot scope must not carry a pair id")
            if [item.slot for item in self.slots] != [self.slot]:
                raise InvalidSyncActionError("slot scope must contain exactly the selected slot")
        elif self.pair_id is not None or self.slot is not None:
            raise InvalidSyncActionError("all-slot scope must not carry a pair id or slot")

    @property
    def pair_slots(self) -> tuple[SyncSlotScope, ...]:
        """Slots sorted lexicographically, the canonical artifact order."""
        return tuple(sorted(self.slots, key=lambda item: item.slot))


@dataclass(frozen=True, slots=True)
class SyncDeletePreview:
    """Report-only deletion candidate; this slice never dispatches a delete."""

    path: CanonicalPath
    target: FileEvidence
    leader_device_id: DeviceId
    proof: SyncDeleteProof

    def __post_init__(self) -> None:
        if not isinstance(self.path, CanonicalPath) or not self.path.path.value.parts:
            raise InvalidSyncActionError("delete preview requires a file path")
        if not isinstance(self.target, FileEvidence):
            raise InvalidSyncActionError("delete preview requires target evidence")
        if not isinstance(self.leader_device_id, DeviceId):
            raise InvalidSyncActionError("delete preview requires the leader device")
        if self.proof not in ("exact_locations", "recursive_names"):
            raise InvalidSyncActionError("invalid delete preview proof")


@dataclass(frozen=True, slots=True)
class SyncFileDelete:
    """One promoted DELETE action of a schema-v2 sync plan."""

    path: CanonicalPath
    target: FileEvidence
    leader_device_id: DeviceId
    proof: SyncDeleteProof

    def __post_init__(self) -> None:
        if not isinstance(self.path, CanonicalPath) or not self.path.path.value.parts:
            raise InvalidSyncActionError("sync delete requires a file path")
        if not isinstance(self.target, FileEvidence):
            raise InvalidSyncActionError("sync delete requires target evidence")
        if not isinstance(self.leader_device_id, DeviceId):
            raise InvalidSyncActionError("sync delete requires the leader device")
        if self.proof not in ("exact_locations", "recursive_names"):
            raise InvalidSyncActionError("invalid sync delete proof")


@dataclass(frozen=True, slots=True)
class SyncSideIssue:
    """One bounded observation problem of one side; no file bytes or secrets."""

    device_id: DeviceId
    code: str
    path: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.device_id, DeviceId):
            raise InvalidSyncActionError("sync side issue requires a device id")
        if not isinstance(self.code, str) or not self.code.strip():
            raise InvalidSyncActionError("sync side issue code must not be empty")
        if self.path is not None and (not isinstance(self.path, str) or not self.path):
            raise InvalidSyncActionError("sync side issue path must be a non-empty string or None")


@dataclass(frozen=True, slots=True)
class SyncBlocker:
    """Global plan blocker; conflicts are deliberately not global blockers."""

    code: Literal["invalid_coverage", "artifact_limit"]
    slot: str | None = None

    def __post_init__(self) -> None:
        if self.code not in ("invalid_coverage", "artifact_limit"):
            raise InvalidSyncActionError("invalid global sync blocker code")
        if self.slot is not None and (not isinstance(self.slot, str) or not self.slot.strip()):
            raise InvalidSyncActionError("sync blocker slot must be a non-empty string or None")


@dataclass(frozen=True, slots=True)
class SyncCounts:
    """Non-executable equality counters reported by the dry plan."""

    metadata_match: int = 0
    content_match: int = 0

    def __post_init__(self) -> None:
        if type(self.metadata_match) is not int or self.metadata_match < 0:
            raise InvalidSyncActionError("metadata match count must be a non-negative integer")
        if type(self.content_match) is not int or self.content_match < 0:
            raise InvalidSyncActionError("content match count must be a non-negative integer")


def _root_kind(raw: str) -> DeviceKind:
    return DeviceKind.WINDOWS if PureWindowsPath(raw).drive else DeviceKind.ANDROID


def _root_in(target: DeviceRoot, roots: tuple[DeviceRoot, ...]) -> bool:
    kind = _root_kind(target.raw)
    key = path_key(kind, target.raw)
    return any(path_key(kind, root.raw) == key for root in roots)


def _root_for(kind: DeviceKind, raw: str) -> PurePath:
    return device_path(kind, raw)


def _kind_of(raw: str) -> DeviceKind:
    return DeviceKind.WINDOWS if PureWindowsPath(raw).drive else DeviceKind.ANDROID


def _within(raw: str, root: DeviceRoot) -> bool:
    kind = _kind_of(raw)
    try:
        return _root_for(kind, raw).is_relative_to(_root_for(kind, root.raw))
    except Exception as exc:
        raise InvalidSyncActionError(f"cannot compare path {raw!r} with root {root.raw!r}") from exc


@dataclass(frozen=True, slots=True)
class FrozenSyncPlan:
    """Immutable, versioned plan projection safe to persist and execute.

    Only COPY actions are executable. A sealed plan always carries the complete
    request scope, three semantic fingerprints, the plan digest and the report
    sections. Legacy mutable plans are refused at construction.
    """

    topology: SyncTopology
    actions: tuple[SyncAction, ...]
    conflicts: tuple[SyncConflict, ...]
    plan_id: str
    created_at: datetime
    left_device_id: DeviceId
    right_device_id: DeviceId
    leader_device_id: DeviceId | None
    structure_mode: FileStructureMode
    scope: ResolvedSyncScope
    config_fingerprint: str
    left_fingerprint: str
    right_fingerprint: str
    plan_fingerprint: str
    observations_complete: bool
    issues: tuple[SyncSideIssue, ...] = ()
    blockers: tuple[SyncBlocker, ...] = ()
    counts: SyncCounts = field(default_factory=SyncCounts)
    delete_previews: tuple[SyncDeletePreview, ...] = ()
    delete_actions: tuple[SyncFileDelete, ...] = ()
    algorithm_version: int = 2

    def __post_init__(self) -> None:
        object.__setattr__(self, "actions", tuple(self.actions))
        object.__setattr__(self, "conflicts", tuple(self.conflicts))
        object.__setattr__(self, "issues", tuple(self.issues))
        object.__setattr__(self, "blockers", tuple(self.blockers))
        object.__setattr__(self, "delete_previews", tuple(self.delete_previews))
        object.__setattr__(self, "delete_actions", tuple(self.delete_actions))
        if not isinstance(self.topology, SyncTopology):
            raise InvalidSyncActionError("invalid sync topology")
        if not isinstance(self.structure_mode, FileStructureMode):
            raise InvalidSyncActionError("invalid file structure mode")
        if type(self.algorithm_version) is not int or self.algorithm_version not in (2, 3):
            raise InvalidSyncActionError("sealed sync plans require algorithm version 2 or 3")
        if self.algorithm_version == 2 and self.delete_actions:
            raise InvalidSyncActionError("algorithm version 2 plans cannot contain delete actions")
        if not isinstance(self.plan_id, str) or _HEX32.fullmatch(self.plan_id) is None:
            raise InvalidSyncActionError("sealed sync plan id must be 32 lowercase hex characters")
        if not isinstance(self.created_at, datetime) or self.created_at.utcoffset() is None:
            raise InvalidSyncActionError("sealed sync plan creation time must be timezone-aware")
        object.__setattr__(self, "created_at", self.created_at.astimezone(UTC))
        if not isinstance(self.left_device_id, DeviceId) or not isinstance(self.right_device_id, DeviceId):
            raise InvalidSyncActionError("sealed sync plan requires both device ids")
        if self.left_device_id == self.right_device_id:
            raise InvalidSyncActionError("sealed sync plan requires two different devices")
        if self.leader_device_id is not None and not isinstance(self.leader_device_id, DeviceId):
            raise InvalidSyncActionError("sealed sync plan leader must be a device id or None")
        if self.topology is SyncTopology.BIDIRECTIONAL:
            if self.leader_device_id is not None:
                raise InvalidSyncActionError("bidirectional plans must not have a leader")
        else:
            if self.leader_device_id not in (self.left_device_id, self.right_device_id):
                raise InvalidSyncActionError("master plans require the leader to be one of the selected devices")
        if not isinstance(self.scope, ResolvedSyncScope):
            raise InvalidSyncActionError("sealed sync plan requires a resolved scope")
        for name, value in (
            ("config_fingerprint", self.config_fingerprint),
            ("left_fingerprint", self.left_fingerprint),
            ("right_fingerprint", self.right_fingerprint),
            ("plan_fingerprint", self.plan_fingerprint),
        ):
            if not isinstance(value, str) or _HEX64.fullmatch(value) is None:
                raise InvalidSyncActionError(f"{name} must be a lowercase SHA-256 digest")
        if not isinstance(self.observations_complete, bool):
            raise InvalidSyncActionError("sealed sync plan completeness must be a boolean")
        for issue in self.issues:
            if not isinstance(issue, SyncSideIssue):
                raise InvalidSyncActionError("sealed sync issues must be SyncSideIssue values")
            if issue.device_id not in (self.left_device_id, self.right_device_id):
                raise InvalidSyncActionError("sync issue must belong to a plan device")
        for blocker in self.blockers:
            if not isinstance(blocker, SyncBlocker):
                raise InvalidSyncActionError("sealed sync blockers must be SyncBlocker values")
            if blocker.slot is not None and blocker.slot not in {item.slot for item in self.scope.slots}:
                raise InvalidSyncActionError("sync blocker slot must belong to the plan scope")
        if not isinstance(self.counts, SyncCounts):
            raise InvalidSyncActionError("sealed sync counts must be SyncCounts")
        for conflict in self.conflicts:
            if conflict.reason not in _SEALED_CONFLICT_REASONS:
                raise InvalidSyncActionError(f"invalid sealed conflict reason: {conflict.reason!r}")
            if conflict.resolution not in _SEALED_RESOLUTIONS:
                raise InvalidSyncActionError(f"invalid sealed conflict resolution: {conflict.resolution!r}")
            if any(item.location.device_id != conflict.left for item in conflict.left_evidence):
                raise InvalidSyncActionError("left conflict evidence must belong to the left device")
            if any(item.location.device_id != conflict.right for item in conflict.right_evidence):
                raise InvalidSyncActionError("right conflict evidence must belong to the right device")
        for preview in self.delete_previews:
            if not isinstance(preview, SyncDeletePreview):
                raise InvalidSyncActionError("sealed sync previews must be SyncDeletePreview values")
            if preview.target.location.device_id not in (self.left_device_id, self.right_device_id):
                raise InvalidSyncActionError("delete preview target must belong to a plan device")
        if self.topology is SyncTopology.BIDIRECTIONAL and self.delete_actions:
            raise InvalidSyncActionError("bidirectional sync can never execute DELETE actions")
        delete_physical: set[tuple[str, str]] = set()
        delete_paths: set[tuple[str, str]] = set()
        expected_proof = (
            "exact_locations" if self.structure_mode is FileStructureMode.PRESERVE_TREE else "recursive_names"
        )
        for delete in self.delete_actions:
            if not isinstance(delete, SyncFileDelete):
                raise InvalidSyncActionError("sealed sync deletes must be SyncFileDelete values")
            if delete.target.location.device_id not in (self.left_device_id, self.right_device_id):
                raise InvalidSyncActionError("delete target must belong to a plan device")
            if delete.leader_device_id not in (self.left_device_id, self.right_device_id):
                raise InvalidSyncActionError("delete leader must belong to the plan devices")
            if delete.path.slot not in {item.slot for item in self.scope.slots}:
                raise InvalidSyncActionError("delete action lies outside the plan scope")
            if (
                self.topology is not SyncTopology.BIDIRECTIONAL
                and delete.target.location.device_id == self.leader_device_id
            ):
                raise InvalidSyncActionError("the leader device cannot be a delete target")
            if delete.proof != expected_proof:
                raise InvalidSyncActionError("delete proof does not match the sealed layout")
            physical = (
                delete.target.location.device_id.value,
                path_key(_kind_of(delete.target.location.raw_path), delete.target.location.raw_path),
            )
            for existing_device, existing_key in delete_physical:
                if existing_device == physical[0] and _keys_related(existing_key, physical[1]):
                    raise InvalidSyncActionError("delete targets must not intersect")
            delete_physical.add(physical)
            canonical = (delete.path.slot, str(delete.path.path.value).casefold())
            if any(slot == canonical[0] and _path_related_text(path, canonical[1]) for slot, path in delete_paths):
                raise InvalidSyncActionError("delete paths must not intersect")
            delete_paths.add(canonical)
            slot_scope = next((item for item in self.scope.slots if item.slot == delete.path.slot), None)
            if slot_scope is None:
                raise InvalidSyncActionError("delete path lies outside the sealed scope")
            follower_roots = (
                slot_scope.right_roots if delete.leader_device_id == self.left_device_id else slot_scope.left_roots
            )
            if not follower_roots or not any(_within(delete.target.location.raw_path, root) for root in follower_roots):
                raise InvalidSyncActionError("delete target lies outside the follower roots")
        for preview in self.delete_previews:
            for delete in self.delete_actions:
                if preview.path.slot == delete.path.slot and str(preview.path.path.value) == str(
                    delete.path.path.value
                ):
                    continue
                if _path_related(preview.path, delete.path):
                    raise InvalidSyncActionError("delete intersects an unpromoted preview component")
                preview_key = path_key(_kind_of(preview.target.location.raw_path), preview.target.location.raw_path)
                delete_key = path_key(_kind_of(delete.target.location.raw_path), delete.target.location.raw_path)
                if preview.target.location.device_id == delete.target.location.device_id and _keys_related(
                    preview_key, delete_key
                ):
                    raise InvalidSyncActionError("delete intersects an unpromoted preview target")
        slot_roots = {item.slot: item for item in self.scope.slots}
        blocked_keys = {
            (conflict.path.slot, str(conflict.path.path.value).lower())
            for conflict in self.conflicts
            if conflict.path.path.value.parts
        }
        blocked_keys.update(
            (preview.path.slot, str(preview.path.path.value).lower()) for preview in self.delete_previews
        )
        blocked_keys.update((delete.path.slot, str(delete.path.path.value).lower()) for delete in self.delete_actions)
        blocked_locations = {
            (
                evidence.location.device_id.value,
                path_key(_kind_of(evidence.location.raw_path), evidence.location.raw_path),
            )
            for conflict in self.conflicts
            for evidence in (*conflict.left_evidence, *conflict.right_evidence)
        }
        blocked_locations.update(
            (
                preview.target.location.device_id.value,
                path_key(_kind_of(preview.target.location.raw_path), preview.target.location.raw_path),
            )
            for preview in self.delete_previews
        )
        blocked_locations.update(
            (
                delete.target.location.device_id.value,
                path_key(_kind_of(delete.target.location.raw_path), delete.target.location.raw_path),
            )
            for delete in self.delete_actions
        )
        targets: list[tuple[str, str]] = []
        for action in self.actions:
            if not isinstance(action, SyncAction):
                raise InvalidSyncActionError("sealed sync actions must be SyncAction values")
            if action.kind is not SyncActionKind.COPY:
                raise InvalidSyncActionError("sealed sync plans may contain only COPY actions")
            assert action.source is not None
            if action.source.device_id not in (self.left_device_id, self.right_device_id):
                raise InvalidSyncActionError("copy source must be one of the plan devices")
            if action.target.device_id not in (self.left_device_id, self.right_device_id):
                raise InvalidSyncActionError("copy target must be one of the plan devices")
            slot_scope = slot_roots.get(action.path.slot)
            if slot_scope is None:
                raise InvalidSyncActionError("copy action lies outside the plan scope")
            if action.source.device_id == self.left_device_id:
                source_roots = slot_scope.left_roots
                target_roots = (slot_scope.right_target,) if slot_scope.right_target is not None else ()
                expected_target_device = self.right_device_id
            else:
                source_roots = slot_scope.right_roots
                target_roots = (slot_scope.left_target,) if slot_scope.left_target is not None else ()
                expected_target_device = self.left_device_id
            if action.target.device_id != expected_target_device:
                raise InvalidSyncActionError("copy direction does not match the selected scope")
            if not any(_within(action.source.raw_path, root) for root in source_roots):
                raise InvalidSyncActionError("copy source is outside the selected scope roots")
            if not any(_within(action.target.raw_path, root) for root in target_roots):
                raise InvalidSyncActionError("copy target is outside the selected target root")
            source_key = (
                action.path.slot,
                str(action.path.path.value).lower(),
            )
            if source_key in blocked_keys:
                raise InvalidSyncActionError("copy source intersects a blocked plan path")
            for location in (action.source, action.target):
                key = path_key(_kind_of(location.raw_path), location.raw_path)
                if any(
                    device_id == location.device_id.value and _keys_related(key, blocked)
                    for device_id, blocked in blocked_locations
                ):
                    raise InvalidSyncActionError("copy location intersects a blocked plan observation")
            target_key = (
                action.target.device_id.value,
                path_key(_kind_of(action.target.raw_path), action.target.raw_path),
            )
            targets.append(target_key)
            if any(
                conflict.path.slot == action.path.slot
                and conflict.path.path.value.parts
                and _path_related(conflict.path, action.path)
                for conflict in self.conflicts
            ):
                raise InvalidSyncActionError("copy path intersects a conflicted component")
        if len(targets) != len(set(targets)):
            raise InvalidSyncActionError("multiple sealed actions target the same location")
        for index, (device, key) in enumerate(targets):
            for other_device, other_key in targets[index + 1 :]:
                if device != other_device:
                    continue
                if _keys_related(key, other_key):
                    raise InvalidSyncActionError("sealed action targets collide by ancestor/descendant path")

    @property
    def ledger_action_count(self) -> int:
        return len(self.actions) + len(self.delete_actions)

    def validate_for_execution(self, devices: Sequence[Device]) -> None:
        """Validate the sealed projection against the current device descriptors."""
        if self.blockers:
            raise InvalidSyncActionError("global blockers prevent execution")
        by_id = {device.device_id: device for device in devices}
        if len(by_id) != len(devices):
            raise InvalidSyncActionError("device descriptors must have unique IDs")
        if set(by_id) != {self.left_device_id, self.right_device_id}:
            raise InvalidSyncActionError("sealed plan devices must match the supplied descriptors")
        left = by_id[self.left_device_id]
        right = by_id[self.right_device_id]
        if left.kind is right.kind:
            raise InvalidSyncActionError("sync requires two different device kinds")
        if self.topology is SyncTopology.MASTER_PC:
            if self.leader_device_id not in (left.device_id, right.device_id):
                raise InvalidSyncActionError("master_pc requires a selected leader device")
            if by_id[self.leader_device_id].kind is not DeviceKind.WINDOWS:
                raise InvalidSyncActionError("master_pc requires a Windows leader")
        elif self.topology is SyncTopology.MASTER_ANDROID:
            if self.leader_device_id not in (left.device_id, right.device_id):
                raise InvalidSyncActionError("master_android requires a selected leader device")
            if by_id[self.leader_device_id].kind is not DeviceKind.ANDROID:
                raise InvalidSyncActionError("master_android requires an Android leader")
        for action in self.actions:
            assert action.source is not None
            source_device = by_id[action.source.device_id]
            target_device = by_id[action.target.device_id]
            if source_device.kind is target_device.kind:
                raise InvalidSyncActionError("copy must move between different device kinds")
            if self.topology is SyncTopology.MASTER_PC:
                if source_device.kind is not DeviceKind.WINDOWS or target_device.kind is not DeviceKind.ANDROID:
                    raise InvalidSyncActionError("master_pc plans may copy only Windows to Android")
                if source_device.device_id != self.leader_device_id:
                    raise InvalidSyncActionError("copy source must be the configured master device")
            elif self.topology is SyncTopology.MASTER_ANDROID:
                if source_device.kind is not DeviceKind.ANDROID or target_device.kind is not DeviceKind.WINDOWS:
                    raise InvalidSyncActionError("master_android plans may copy only Android to Windows")
                if source_device.device_id != self.leader_device_id:
                    raise InvalidSyncActionError("copy source must be the configured master device")
            source_canonical = to_canonical(action.source, source_device)
            if source_canonical is None or source_canonical != action.path:
                raise InvalidSyncActionError("copy source does not round-trip to the action path")
            target_canonical = to_canonical(action.target, target_device)
            if target_canonical is None or target_canonical.slot != action.path.slot:
                raise InvalidSyncActionError("copy target lies outside its library slot")
            for location, device in ((action.source, source_device), (action.target, target_device)):
                raw = device_path(device.kind, location.raw_path)
                if any(raw.is_relative_to(device_path(device.kind, root.raw)) for root in device.excluded):
                    raise InvalidSyncActionError("copy location targets an excluded subtree")


def _keys_related(left: str, right: str) -> bool:
    separator = "\\" if "\\" in left or "\\" in right else "/"
    left_normalized = left.replace("\\", separator).rstrip(separator)
    right_normalized = right.replace("\\", separator).rstrip(separator)
    return (
        left_normalized == right_normalized
        or left_normalized.startswith(right_normalized + separator)
        or right_normalized.startswith(left_normalized + separator)
    )


def _path_related_text(left: str, right: str) -> bool:
    return left == right or left.startswith(right.rstrip("/") + "/") or right.startswith(left.rstrip("/") + "/")


def _path_related(left: CanonicalPath, right: CanonicalPath) -> bool:
    if left.slot != right.slot:
        return False
    left_text = str(left.path.value)
    right_text = str(right.path.value)
    return (
        left_text == right_text
        or left_text.startswith(right_text.rstrip("/") + "/")
        or right_text.startswith(left_text.rstrip("/") + "/")
    )


@dataclass(slots=True)
class SyncPlan:
    """Legacy mutable planning result kept for existing clients and tests."""

    topology: SyncTopology
    actions: list[SyncAction] = field(default_factory=list)
    conflicts: list[SyncConflict] = field(default_factory=list)
    plan_id: str = ""
    created_at: datetime | None = None
    leader_device_id: DeviceId | None = None
    structure_mode: FileStructureMode = FileStructureMode.PRESERVE_TREE
    scope_pair_id: str | None = None
    scope_slot: str | None = None
    source_fingerprint: str = ""
    target_fingerprint: str = ""
    config_fingerprint: str = ""
    algorithm_version: int = 1
    delete_previews: list[SyncDeletePreview] = field(default_factory=list)
    counts: SyncCounts = field(default_factory=SyncCounts)
    observations_complete: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.topology, SyncTopology):
            raise InvalidSyncActionError("invalid sync topology")
        if not isinstance(self.structure_mode, FileStructureMode):
            raise InvalidSyncActionError("invalid file structure mode")
        if self.created_at is not None and self.created_at.utcoffset() is None:
            raise InvalidSyncActionError("plan timestamp must be timezone-aware")
        if self.algorithm_version < 1 or type(self.algorithm_version) is not int:
            raise InvalidSyncActionError("plan algorithm version must be a positive integer")
        if self.scope_pair_id is not None and not self.scope_pair_id.strip():
            raise InvalidSyncActionError("plan pair scope must not be empty")
        if self.scope_slot is not None and not self.scope_slot.strip():
            raise InvalidSyncActionError("plan slot scope must not be empty")
        if any(not isinstance(action, SyncAction) for action in self.actions):
            raise InvalidSyncActionError("plan actions must be SyncAction values")
        if any(not isinstance(conflict, SyncConflict) for conflict in self.conflicts):
            raise InvalidSyncActionError("plan conflicts must be SyncConflict values")
        if any(not isinstance(preview, SyncDeletePreview) for preview in self.delete_previews):
            raise InvalidSyncActionError("plan previews must be SyncDeletePreview values")

    @property
    def sealed_actions(self) -> tuple[SyncAction, ...]:
        """Immutable action projection used by executors and persistence."""
        return tuple(self.actions)

    @property
    def sealed_conflicts(self) -> tuple[SyncConflict, ...]:
        """Immutable conflict projection used by executors and persistence."""
        return tuple(self.conflicts)

    def seal(self) -> FrozenSyncPlan:
        """Legacy plans cannot be sealed; the scope-aware planner builds v2 plans."""
        raise InvalidSyncActionError("legacy mutable plans cannot be sealed; use the scope-aware planner")

    def validate_for_execution(self, devices: Sequence[Device]) -> None:
        """Refuse unresolved conflicts, duplicate destinations and unsafe lifetimes.

        Device descriptors supply platform-aware path semantics and the current
        allowed scope. For DELETE, `action.path` must match the target; for COPY,
        it must match the source, while the target may use a different relative
        path in FLAT layout but never another slot. A DELETE of a path that a
        later COPY reads is refused. COPY followed by DELETE is allowed only
        under sequential fail-stop execution: the executor must not run the
        DELETE after a failed or uncertain source COPY. A COPY may not read a
        path created by another action of this plan, because preconditions refer
        to the observation taken before execution; such a pipeline requires a
        separate replan. This is lexical validation, not symlink/race protection.
        """
        if self.conflicts:
            raise InvalidSyncActionError("unresolved conflicts prevent execution")
        by_id = {device.device_id: device for device in devices}
        if len(by_id) != len(devices):
            raise InvalidSyncActionError("device descriptors must have unique IDs")
        if self.leader_device_id is not None:
            leader = by_id.get(self.leader_device_id)
            if leader is None:
                raise InvalidSyncActionError("plan references an unknown leader device")
            expected_kind = DeviceKind.WINDOWS if self.topology is SyncTopology.MASTER_PC else DeviceKind.ANDROID
            if self.topology is not SyncTopology.BIDIRECTIONAL and leader.kind is not expected_kind:
                raise InvalidSyncActionError("leader device kind does not match plan topology")

        def device_for(location: DeviceLocation) -> Device:
            device = by_id.get(location.device_id)
            if device is None:
                raise InvalidSyncActionError("action references an unknown device")
            canonical = to_canonical(location, device)
            if canonical is None or not canonical.path.value.parts:
                raise InvalidSyncActionError("file operation must stay inside a managed library root")
            raw = device_path(device.kind, location.raw_path)
            if any(raw.is_relative_to(device_path(device.kind, root.raw)) for root in device.excluded):
                raise InvalidSyncActionError("file operation targets an excluded subtree")
            return device

        def matches(location: DeviceLocation, device: Device, canonical: CanonicalPath) -> bool:
            observed = to_canonical(location, device)
            if observed is None or observed.slot != canonical.slot:
                return False
            if device.kind is DeviceKind.WINDOWS:
                return str(observed.path.value).lower() == str(canonical.path.value).lower()
            return observed.path == canonical.path

        def key(device: Device, location: DeviceLocation) -> tuple[str, str]:
            return (device.device_id.value, path_key(device.kind, location.raw_path))

        targets: list[tuple[str, str]] = []
        copy_targets: set[tuple[str, str]] = set()
        copies: list[tuple[int, Device, DeviceLocation]] = []
        delete_positions: dict[tuple[str, str], int] = {}
        for index, action in enumerate(self.actions):
            target_device = device_for(action.target)
            source_device: Device | None = None
            if action.source is not None:
                source_device = device_for(action.source)
            if action.kind is SyncActionKind.COPY:
                assert action.source is not None and source_device is not None
                if not matches(action.source, source_device, action.path):
                    raise InvalidSyncActionError("copy action path must match its source location")
                target_canonical = to_canonical(action.target, target_device)
                assert target_canonical is not None
                if target_canonical.slot != action.path.slot:
                    raise InvalidSyncActionError("copy target must stay in the action's library slot")
                if self.leader_device_id is not None and self.topology is SyncTopology.MASTER_PC:
                    if source_device.kind is not DeviceKind.WINDOWS or target_device.kind is not DeviceKind.ANDROID:
                        raise InvalidSyncActionError("master_pc plans may copy only Windows to Android")
                    if source_device.device_id != self.leader_device_id:
                        raise InvalidSyncActionError("copy source must be the configured master device")
                elif self.leader_device_id is not None and self.topology is SyncTopology.MASTER_ANDROID:
                    if source_device.kind is not DeviceKind.ANDROID or target_device.kind is not DeviceKind.WINDOWS:
                        raise InvalidSyncActionError("master_android plans may copy only Android to Windows")
                    if source_device.device_id != self.leader_device_id:
                        raise InvalidSyncActionError("copy source must be the configured master device")
                copies.append((index, source_device, action.source))
                target_key = key(target_device, action.target)
                copy_targets.add(target_key)
                targets.append(target_key)
            elif action.kind is SyncActionKind.DELETE:
                if not matches(action.target, target_device, action.path):
                    raise InvalidSyncActionError("delete action path must match its target location")
                if self.leader_device_id is not None and self.topology is SyncTopology.MASTER_PC:
                    if target_device.kind is not DeviceKind.ANDROID:
                        raise InvalidSyncActionError("master_pc plans may delete only Android files")
                    if target_device.device_id == self.leader_device_id:
                        raise InvalidSyncActionError("master device files cannot be deleted")
                elif self.leader_device_id is not None and self.topology is SyncTopology.MASTER_ANDROID:
                    if target_device.kind is not DeviceKind.WINDOWS:
                        raise InvalidSyncActionError("master_android plans may delete only Windows files")
                    if target_device.device_id == self.leader_device_id:
                        raise InvalidSyncActionError("master device files cannot be deleted")
                delete_positions[key(target_device, action.target)] = index
                targets.append(key(target_device, action.target))
        if len(targets) != len(set(targets)):
            raise InvalidSyncActionError("multiple operations target the same location")

        for index, source_device, source in copies:
            source_key = key(source_device, source)
            if source_key in copy_targets:
                raise InvalidSyncActionError("copy source is created by another action in the same plan")
            delete_index = delete_positions.get(source_key)
            if delete_index is not None and delete_index < index:
                raise InvalidSyncActionError("copy source is deleted earlier in the same plan")


__all__ = [
    "EvidenceState",
    "FileEvidence",
    "FileStructureMode",
    "FrozenSyncPlan",
    "ResolvedSyncScope",
    "ScopeMode",
    "SyncAction",
    "SyncActionKind",
    "SyncBlocker",
    "SyncConflict",
    "SyncConflictReason",
    "SyncConflictResolution",
    "SyncCounts",
    "SyncDeletePreview",
    "SyncDeleteProof",
    "SyncFileDelete",
    "SyncPlan",
    "SyncSideIssue",
    "SyncSlotScope",
    "SyncTopology",
]
