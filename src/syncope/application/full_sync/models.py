"""Sealed full-sync plan models (ADR-0033).

A full-sync plan composes one catalog COPY plan, one projected playlist plan
and one immutable deletion plan. Nothing here performs I/O or mutates the
catalog; the orchestrator executes the sealed plan only after the run ledger
has durably recorded it.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from syncope.application.deletion.models import DeletionTarget, PlaylistGuard
from syncope.application.playlists.sync.models import FrozenPlaylistPlan
from syncope.application.settings.enums import ScopePolicy
from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.sync.models import FrozenSyncPlan, SyncTopology
from syncope.domain.tracks.models import TrackId

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX32 = re.compile(r"^[0-9a-f]{32}$")

DELETION_PLAN_SCHEMA_VERSION = 2
FULL_SYNC_PLAN_ALGORITHM_VERSION = 1


class PreservedReason(StrEnum):
    """Why a catalog track survives a full-sync deletion plan."""

    OUTSIDE_PAIR = "outside_pair"
    OUTSIDE_SCOPE = "outside_scope"
    REMAINING_COPY = "remaining_copy"
    OUTSIDE_PLAYLIST_DB_REFS = "outside_playlist_db_refs"
    BIDIRECTIONAL_PREVIEW = "bidirectional_preview"


class WarningSeverity(StrEnum):
    """Whether a warning makes the run partial or is informative only."""

    INFO = "info"
    PARTIAL = "partial"


WARNING_SEVERITIES: dict[str, WarningSeverity] = {
    "unmanaged_orphan": WarningSeverity.PARTIAL,
    "outside_pair_copy_preserved": WarningSeverity.PARTIAL,
    "outside_scope_copy_preserved": WarningSeverity.PARTIAL,
    "outside_playlist_refs_preserved": WarningSeverity.PARTIAL,
    "playlist_references_left": WarningSeverity.PARTIAL,
    "playlist_pair_skipped": WarningSeverity.INFO,
    "missing_entry": WarningSeverity.INFO,
    "bidirectional_preview_preserved": WarningSeverity.INFO,
}

WARNING_CODES = frozenset(WARNING_SEVERITIES)

PRESERVED_PRECEDENCE: tuple[PreservedReason, ...] = (
    PreservedReason.OUTSIDE_PLAYLIST_DB_REFS,
    PreservedReason.OUTSIDE_PAIR,
    PreservedReason.OUTSIDE_SCOPE,
    PreservedReason.REMAINING_COPY,
    PreservedReason.BIDIRECTIONAL_PREVIEW,
)


class FullSyncPhase(StrEnum):
    """Ordered phases of one full-sync run."""

    CATALOG_COPY = "catalog_copy"
    PLAYLIST_WRITE = "playlist_write"
    OMNI_DELETE = "omni_delete"
    DATABASE_CLEANUP = "database_cleanup"
    COMPLETE = "complete"


class FullSyncActionState(StrEnum):
    """Durable state of one run-ledger action."""

    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


class FullSyncActionKind(StrEnum):
    """One mirrored subplan action or final database step."""

    CATALOG_COPY = "catalog_copy"
    PLAYLIST_WRITE = "playlist_write"
    AUDIO_UNLINK = "audio_unlink"
    PLAYLIST_PURGE = "playlist_purge"
    PLAYLIST_DELETE = "playlist_delete"
    CATALOG_INGEST = "catalog_ingest"
    CATALOG_DELETE = "catalog_delete"
    DATABASE_COMMIT = "database_commit"


def _digest_payload(payload: object) -> str:
    text = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def full_sync_config_fingerprint(
    catalog_fingerprint: str,
    playlist_fingerprint: str,
    deletion_fingerprint: str,
    scope_policy: ScopePolicy,
) -> str:
    """Bind all three subplans and the deletion reach into one digest."""
    return _digest_payload(
        {
            "catalog": catalog_fingerprint,
            "playlist": playlist_fingerprint,
            "deletion": deletion_fingerprint,
            "scope_policy": scope_policy.value,
        }
    )


def preferred_preserved_reason(reasons: tuple[PreservedReason, ...]) -> PreservedReason:
    """Collapse all triggers of one track into the documented precedence."""
    if not reasons:
        raise ValueError("a preserved track requires at least one reason")
    for reason in PRESERVED_PRECEDENCE:
        if reason in reasons:
            return reason
    raise ValueError("unknown preserved reason")


@dataclass(frozen=True, slots=True)
class PreservedTrack:
    """One known catalog track whose row is deliberately kept."""

    track_id: TrackId
    reason: PreservedReason

    def __post_init__(self) -> None:
        if type(self.track_id) is not TrackId:
            raise ValueError("a preserved track requires a TrackId")
        if not isinstance(self.reason, PreservedReason):
            raise ValueError("a preserved reason must be a PreservedReason")


@dataclass(frozen=True, slots=True)
class FullSyncUnlink:
    """One exact audio file removed by the master OmniDelete phase."""

    track_id: TrackId
    target: DeletionTarget

    def __post_init__(self) -> None:
        if type(self.track_id) is not TrackId:
            raise ValueError("a full-sync unlink requires a TrackId")
        if type(self.target) is not DeletionTarget:
            raise ValueError("a full-sync unlink requires a deletion target")
        if self.target.expected is None:
            raise ValueError("a full-sync unlink requires sealed file facts")


@dataclass(frozen=True, slots=True)
class PlaylistDeletion:
    """One master-missing playlist file removed with its pair configuration.

    `cleanup_only` is the retry form after a fail-stop: the file is proven
    absent before execution and only database/config rows are cleaned.
    """

    pair_id: str
    manual: bool
    target: DeletionTarget
    expected_pair_digest: str
    cleanup_only: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.pair_id, str) or not self.pair_id.strip():
            raise ValueError("a playlist deletion requires a non-empty pair id")
        if type(self.manual) is not bool:
            raise ValueError("a playlist deletion manual flag must be a boolean")
        if type(self.target) is not DeletionTarget:
            raise ValueError("a playlist deletion requires a deletion target")
        if not isinstance(self.expected_pair_digest, str) or _HEX64.fullmatch(self.expected_pair_digest) is None:
            raise ValueError("a playlist deletion pair digest must be lowercase SHA-256")
        if type(self.cleanup_only) is not bool:
            raise ValueError("a playlist deletion cleanup-only flag must be a boolean")
        if self.cleanup_only:
            if self.target.expected is not None or self.target.sha256 is not None:
                raise ValueError("a cleanup-only playlist deletion must prove absence, not exact facts")
        elif self.target.expected is None or self.target.sha256 is None:
            raise ValueError("a playlist deletion requires exact file facts and a digest")


@dataclass(frozen=True, slots=True)
class FullSyncWarning:
    """One bounded finding of a deletion plan."""

    code: str
    severity: WarningSeverity
    message: str
    track_id: TrackId | None = None
    device_id: DeviceId | None = None
    path: str | None = None

    def __post_init__(self) -> None:
        if self.code not in WARNING_CODES:
            raise ValueError(f"unknown full-sync warning code: {self.code!r}")
        if not isinstance(self.severity, WarningSeverity):
            raise ValueError("a warning severity must be a WarningSeverity")
        if WARNING_SEVERITIES[self.code] is not self.severity:
            raise ValueError("a warning severity does not match its code")
        if not isinstance(self.message, str) or not self.message.strip():
            raise ValueError("a warning message must be a non-empty string")
        if self.track_id is not None and type(self.track_id) is not TrackId:
            raise ValueError("a warning track id must be a TrackId or None")
        if self.device_id is not None and type(self.device_id) is not DeviceId:
            raise ValueError("a warning device id must be a DeviceId or None")
        if self.path is not None and (not isinstance(self.path, str) or not self.path):
            raise ValueError("a warning path must be a non-empty string or None")


def _location_key(location: DeviceLocation) -> tuple[str, str]:
    return location.device_id.value, location_keys(location).path_key


@dataclass(frozen=True, slots=True)
class FullSyncDeletionPlan:
    """Immutable deletion half of one full-sync plan."""

    topology: SyncTopology
    scope_policy: ScopePolicy
    unlinks: tuple[FullSyncUnlink, ...]
    playlist_purges: tuple[PlaylistGuard, ...]
    catalog_delete_track_ids: tuple[TrackId, ...]
    preserved_tracks: tuple[PreservedTrack, ...]
    warnings: tuple[FullSyncWarning, ...]
    config_fingerprint: str
    merged_track_ids: tuple[TrackId, ...] = ()
    playlist_deletes: tuple[PlaylistDeletion, ...] = ()
    schema_version: int = DELETION_PLAN_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "unlinks", tuple(self.unlinks))
        object.__setattr__(self, "playlist_purges", tuple(self.playlist_purges))
        object.__setattr__(self, "playlist_deletes", tuple(self.playlist_deletes))
        object.__setattr__(self, "catalog_delete_track_ids", tuple(self.catalog_delete_track_ids))
        object.__setattr__(self, "preserved_tracks", tuple(self.preserved_tracks))
        object.__setattr__(self, "warnings", tuple(self.warnings))
        object.__setattr__(self, "merged_track_ids", tuple(self.merged_track_ids))
        if type(self.schema_version) is not int or self.schema_version not in (1, 2):
            raise ValueError("full-sync deletion plans require schema version 1 or 2")
        if self.schema_version == 1 and self.playlist_deletes:
            raise ValueError("a schema v1 deletion plan cannot contain playlist deletes")
        if not isinstance(self.topology, SyncTopology):
            raise ValueError("a full-sync deletion plan requires a topology")
        if not isinstance(self.scope_policy, ScopePolicy):
            raise ValueError("a full-sync deletion plan requires a scope policy")
        if not isinstance(self.config_fingerprint, str) or _HEX64.fullmatch(self.config_fingerprint) is None:
            raise ValueError("full-sync deletion fingerprint must be lowercase SHA-256")
        if self.topology is SyncTopology.BIDIRECTIONAL and (self.unlinks or self.playlist_deletes):
            raise ValueError("bidirectional full-sync deletion plans cannot unlink or delete playlist files")

        unlink_keys = [_location_key(unlink.target.location) for unlink in self.unlinks]
        if len(unlink_keys) != len(set(unlink_keys)):
            raise ValueError("full-sync unlinks must be unique per physical file")
        purge_keys = [_location_key(guard.original.location) for guard in self.playlist_purges]
        if len(purge_keys) != len(set(purge_keys)):
            raise ValueError("full-sync playlist purges must be unique per physical file")
        if set(unlink_keys) & set(purge_keys):
            raise ValueError("a full-sync unlink cannot also be a playlist purge target")
        for deletion in self.playlist_deletes:
            if type(deletion) is not PlaylistDeletion:
                raise ValueError("playlist deletes must be PlaylistDeletion values")
        playlist_delete_keys = [_location_key(deletion.target.location) for deletion in self.playlist_deletes]
        if len(playlist_delete_keys) != len(set(playlist_delete_keys)):
            raise ValueError("full-sync playlist deletes must be unique per physical file")
        if set(playlist_delete_keys) & set(unlink_keys):
            raise ValueError("a playlist delete cannot also be an audio unlink target")
        if set(playlist_delete_keys) & set(purge_keys):
            raise ValueError("a playlist delete cannot also be a playlist purge target")
        pair_ids = [deletion.pair_id for deletion in self.playlist_deletes]
        if len(pair_ids) != len(set(pair_ids)):
            raise ValueError("full-sync playlist deletes must be unique per pair")

        delete_ids = [track_id.value for track_id in self.catalog_delete_track_ids]
        if len(delete_ids) != len(set(delete_ids)):
            raise ValueError("full-sync catalog deletes must be unique")
        preserved_ids = [track.track_id.value for track in self.preserved_tracks]
        if len(preserved_ids) != len(set(preserved_ids)):
            raise ValueError("preserved tracks must be unique")
        if set(delete_ids) & set(preserved_ids):
            raise ValueError("a track cannot be deleted and preserved in one full-sync plan")
        merged_ids = [track_id.value for track_id in self.merged_track_ids]
        if len(merged_ids) != len(set(merged_ids)):
            raise ValueError("full-sync merged tracks must be unique")
        if set(merged_ids) & (set(delete_ids) | set(preserved_ids)):
            raise ValueError("a merged track cannot also be deleted or preserved")
        if any(type(item) is not TrackId for item in self.catalog_delete_track_ids):
            raise ValueError("catalog deletes must be TrackId values")
        if any(type(item) is not TrackId for item in self.merged_track_ids):
            raise ValueError("merged tracks must be TrackId values")
        for unlink in self.unlinks:
            if type(unlink) is not FullSyncUnlink:
                raise ValueError("unlinks must be FullSyncUnlink values")
        for guard in self.playlist_purges:
            if type(guard) is not PlaylistGuard:
                raise ValueError("playlist purges must be PlaylistGuard values")
        for track in self.preserved_tracks:
            if type(track) is not PreservedTrack:
                raise ValueError("preserved tracks must be PreservedTrack values")
        for warning in self.warnings:
            if type(warning) is not FullSyncWarning:
                raise ValueError("full-sync warnings must be FullSyncWarning values")

    @property
    def has_deletion_targets(self) -> bool:
        """Whether a destructive phase would run at all."""
        return bool(self.unlinks or self.playlist_purges or self.playlist_deletes or self.catalog_delete_track_ids)

    @property
    def partial(self) -> bool:
        """Whether a `partial` warning makes the run incomplete."""
        return any(warning.severity is WarningSeverity.PARTIAL for warning in self.warnings)


@dataclass(frozen=True, slots=True)
class FullSyncPlan:
    """Sealed composition of catalog, playlist and deletion subplans."""

    plan_id: str
    created_at: datetime
    left_device_id: DeviceId
    right_device_id: DeviceId
    topology: SyncTopology
    scope_policy: ScopePolicy
    catalog_plan: FrozenSyncPlan
    playlist_plan: FrozenPlaylistPlan
    deletion_plan: FullSyncDeletionPlan
    config_fingerprint: str
    algorithm_version: int = FULL_SYNC_PLAN_ALGORITHM_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.plan_id, str) or _HEX32.fullmatch(self.plan_id) is None:
            raise ValueError("a full-sync plan id must be 32 lowercase hex characters")
        if not isinstance(self.created_at, datetime) or self.created_at.utcoffset() is None:
            raise ValueError("a full-sync plan creation time must be timezone-aware")
        object.__setattr__(self, "created_at", self.created_at.astimezone(UTC))
        if type(self.left_device_id) is not DeviceId or type(self.right_device_id) is not DeviceId:
            raise ValueError("a full-sync plan requires both device ids")
        if self.left_device_id == self.right_device_id:
            raise ValueError("a full-sync plan requires two different devices")
        if not isinstance(self.topology, SyncTopology):
            raise ValueError("a full-sync plan requires a topology")
        if not isinstance(self.scope_policy, ScopePolicy):
            raise ValueError("a full-sync plan requires a scope policy")
        if type(self.catalog_plan) is not FrozenSyncPlan:
            raise ValueError("a full-sync plan requires a sealed catalog plan")
        if type(self.playlist_plan) is not FrozenPlaylistPlan:
            raise ValueError("a full-sync plan requires a sealed playlist plan")
        if type(self.deletion_plan) is not FullSyncDeletionPlan:
            raise ValueError("a full-sync plan requires a sealed deletion plan")
        if self.algorithm_version != FULL_SYNC_PLAN_ALGORITHM_VERSION:
            raise ValueError("unsupported full-sync plan algorithm version")

        catalog = self.catalog_plan
        if catalog.plan_id != self.plan_id:
            raise ValueError("the catalog subplan id must equal the full-sync plan id")
        if catalog.left_device_id != self.left_device_id or catalog.right_device_id != self.right_device_id:
            raise ValueError("the catalog subplan devices do not match the full-sync plan")
        if catalog.topology is not self.topology:
            raise ValueError("the catalog subplan topology does not match the full-sync plan")
        if catalog.algorithm_version != 2:
            raise ValueError("full sync requires an algorithm version 2 catalog plan")
        if catalog.delete_actions:
            raise ValueError("full sync never executes catalog DELETE actions")
        if catalog.blockers or catalog.conflicts:
            raise ValueError("full sync requires a complete blocker-free catalog plan")
        playlist = self.playlist_plan
        if playlist.left_device_id != self.left_device_id or playlist.right_device_id != self.right_device_id:
            raise ValueError("the playlist subplan devices do not match the full-sync plan")
        if playlist.schema_version != 3 or playlist.algorithm_version != 3:
            raise ValueError("full sync requires a schema version 3 playlist plan")
        deletion = self.deletion_plan
        if deletion.topology is not self.topology:
            raise ValueError("the deletion subplan topology does not match the full-sync plan")
        if deletion.scope_policy is not self.scope_policy:
            raise ValueError("the deletion subplan scope policy does not match the full-sync plan")
        if not isinstance(self.config_fingerprint, str) or _HEX64.fullmatch(self.config_fingerprint) is None:
            raise ValueError("the full-sync config fingerprint must be lowercase SHA-256")
        expected = full_sync_config_fingerprint(
            catalog.config_fingerprint,
            playlist.config_fingerprint,
            deletion.config_fingerprint,
            self.scope_policy,
        )
        if expected != self.config_fingerprint:
            raise ValueError("the full-sync config fingerprint does not match its subplans")

        write_keys: set[tuple[str, str]] = set()
        for write in playlist.writes:
            write_keys.add(_location_key(write.target.location))
        if _unlink_keys(deletion) & write_keys:
            raise ValueError("a playlist write target cannot be an audio unlink target")
        if _purge_keys(deletion) & write_keys:
            raise ValueError("a playlist write target cannot be a playlist purge target")
        if _playlist_delete_keys(deletion) & write_keys:
            raise ValueError("a playlist write target cannot be a playlist delete target")
        delete_values = {track_id.value for track_id in deletion.catalog_delete_track_ids}
        preserved_values = {track.track_id.value for track in deletion.preserved_tracks}
        if delete_values & preserved_values:
            raise ValueError("a catalog delete cannot also be preserved")


def _unlink_keys(plan: FullSyncDeletionPlan) -> set[tuple[str, str]]:
    return {_location_key(unlink.target.location) for unlink in plan.unlinks}


def _purge_keys(plan: FullSyncDeletionPlan) -> set[tuple[str, str]]:
    return {_location_key(guard.original.location) for guard in plan.playlist_purges}


def _playlist_delete_keys(plan: FullSyncDeletionPlan) -> set[tuple[str, str]]:
    return {_location_key(deletion.target.location) for deletion in plan.playlist_deletes}


@dataclass(frozen=True, slots=True)
class DeletionCandidatePlan:
    """Provisional deletion result used before playlist purges are sealed."""

    unlinks: tuple[FullSyncUnlink, ...] = ()
    catalog_delete_track_ids: tuple[TrackId, ...] = ()
    preserved_tracks: tuple[PreservedTrack, ...] = ()
    warnings: tuple[FullSyncWarning, ...] = ()
    merged_track_ids: tuple[TrackId, ...] = ()
    playlist_purge_track_ids: tuple[TrackId, ...] = ()
    purge_path_keys: frozenset[str] = frozenset()
    suppressed_path_keys: frozenset[tuple[str, str]] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "unlinks", tuple(self.unlinks))
        object.__setattr__(self, "catalog_delete_track_ids", tuple(self.catalog_delete_track_ids))
        object.__setattr__(self, "preserved_tracks", tuple(self.preserved_tracks))
        object.__setattr__(self, "warnings", tuple(self.warnings))
        object.__setattr__(self, "merged_track_ids", tuple(self.merged_track_ids))
        object.__setattr__(self, "playlist_purge_track_ids", tuple(self.playlist_purge_track_ids))
        object.__setattr__(self, "purge_path_keys", frozenset(self.purge_path_keys))
        object.__setattr__(self, "suppressed_path_keys", frozenset(self.suppressed_path_keys))


__all__ = [
    "DELETION_PLAN_SCHEMA_VERSION",
    "FULL_SYNC_PLAN_ALGORITHM_VERSION",
    "PRESERVED_PRECEDENCE",
    "WARNING_CODES",
    "WARNING_SEVERITIES",
    "DeletionCandidatePlan",
    "FullSyncActionKind",
    "FullSyncActionState",
    "FullSyncDeletionPlan",
    "FullSyncPhase",
    "FullSyncPlan",
    "FullSyncUnlink",
    "FullSyncWarning",
    "PlaylistDeletion",
    "PreservedReason",
    "PreservedTrack",
    "WarningSeverity",
    "full_sync_config_fingerprint",
    "preferred_preserved_reason",
]
