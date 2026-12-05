"""Versioned JSON serialization of task DTOs (ADR-0026).

Used by the SQL mapper and by the CLI `--json` output. Payloads carry an
explicit version; unknown versions are rejected instead of being misread.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from syncope.application.dto.catalog import DEFAULT_ANDROID_METADATA_MAX_BYTES
from syncope.application.dto.devices import AdbScanOptions, DeviceCard, ScanOptions
from syncope.application.dto.playlists import (
    PlaylistDetails,
    PlaylistEntryView,
    PlaylistHeader,
)
from syncope.application.dto.tasks import (
    CATALOG_PAYLOAD_VERSION,
    FULL_SYNC_PAYLOAD_VERSION,
    MATCHING_PAYLOAD_VERSION,
    PAYLOAD_VERSION,
    PLAYLIST_PAYLOAD_VERSION,
    PLAYLIST_SYNC_PAYLOAD_VERSION,
    SYNC_PAYLOAD_VERSION,
    CatalogTaskContext,
    CatalogTaskProgress,
    CatalogTaskSummary,
    FullSyncTaskContext,
    FullSyncTaskProgress,
    FullSyncTaskSummary,
    FullSyncTaskWarning,
    MatchingTaskContext,
    MatchingTaskProgress,
    MatchingTaskSummary,
    PlaylistSyncDiagnostic,
    PlaylistSyncTaskContext,
    PlaylistSyncTaskProgress,
    PlaylistSyncTaskSummary,
    PlaylistTaskContext,
    PlaylistTaskDiagnostic,
    PlaylistTaskProgress,
    PlaylistTaskSummary,
    SyncTaskContext,
    SyncTaskProgress,
    SyncTaskSummary,
    TaskContext,
    TaskDiagnostic,
    TaskError,
    TaskEvent,
    TaskKind,
    TaskProgress,
    TaskRecord,
    TaskSummary,
)
from syncope.application.errors import InvalidTaskDataError
from syncope.domain.catalog.models import AndroidMetadataMode, TagMode
from syncope.domain.devices.models import DeviceId, DeviceKind, DeviceRoot
from syncope.domain.tracks.models import FileHash, Track, TrackLocationObservation


def _dt(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _parse_dt(value: Any) -> datetime:
    if not isinstance(value, str):
        raise InvalidTaskDataError("serialized timestamp must be a string")
    return datetime.fromisoformat(value)


def _check_version(data: dict[str, Any]) -> None:
    if data.get("v") != PAYLOAD_VERSION:
        raise InvalidTaskDataError(f"unsupported task payload version: {data.get('v')!r}")


def options_to_dict(options: ScanOptions) -> dict[str, Any]:
    """Effective scan options; the ADB serial is deliberately excluded."""
    return {
        "workers": options.workers,
        "progress_interval": options.progress_interval,
        "adb": None
        if options.adb is None
        else {
            "host": options.adb.host,
            "port": options.adb.port,
            "connect_timeout": options.adb.connect_timeout,
            "read_timeout": options.adb.read_timeout,
            "write_timeout": options.adb.write_timeout,
            "max_connections": options.adb.max_connections,
        },
    }


def options_from_dict(data: dict[str, Any]) -> ScanOptions:
    """Rebuild frozen options from a serialized payload."""
    adb = data.get("adb")
    return ScanOptions(
        workers=data["workers"],
        progress_interval=data["progress_interval"],
        adb=None
        if adb is None
        else AdbScanOptions(
            host=adb["host"],
            port=adb["port"],
            connect_timeout=adb["connect_timeout"],
            read_timeout=adb["read_timeout"],
            write_timeout=adb["write_timeout"],
            max_connections=adb["max_connections"],
        ),
    )


def context_to_dict(
    context: TaskContext
    | CatalogTaskContext
    | PlaylistTaskContext
    | MatchingTaskContext
    | SyncTaskContext
    | PlaylistSyncTaskContext
    | FullSyncTaskContext,
) -> dict[str, Any]:
    """Request context: device, root mapping, options and config fingerprint."""
    if isinstance(context, FullSyncTaskContext):
        return {
            "v": FULL_SYNC_PAYLOAD_VERSION,
            "left_device_id": context.left_device_id.value,
            "right_device_id": context.right_device_id.value,
            "plan_id": context.plan_id,
            "catalog_plan_id": context.catalog_plan_id,
            "playlist_plan_id": context.playlist_plan_id,
            "topology": context.topology,
            "scope_policy": context.scope_policy,
            "slot": context.slot,
            "pair_id": context.pair_id,
            "playlist_pair_id": context.playlist_pair_id,
        }
    if isinstance(context, PlaylistSyncTaskContext):
        return {
            "v": PLAYLIST_SYNC_PAYLOAD_VERSION,
            "left_device_id": context.left_device_id.value,
            "right_device_id": context.right_device_id.value,
            "pair_id": context.pair_id,
            "plan_id": context.plan_id,
            "save": context.save,
        }
    if isinstance(context, MatchingTaskContext):
        return {
            "v": MATCHING_PAYLOAD_VERSION,
            "local_device_id": context.local_device_id.value,
            "remote_device_id": context.remote_device_id.value,
            "local_kind": context.local_kind.value,
            "remote_kind": context.remote_kind.value,
            "pair_id": context.pair_id,
            "pair_slot": context.pair_slot,
            "scope_fingerprint": context.scope_fingerprint,
            "policy_fingerprint": context.policy_fingerprint,
            "accept_score": context.accept_score,
            "active_rule_count": context.active_rule_count,
            "algorithm_version": context.algorithm_version,
            "scope": context.scope,
        }
    if isinstance(context, SyncTaskContext):
        return {
            "v": SYNC_PAYLOAD_VERSION,
            "left_device_id": context.left_device_id.value,
            "right_device_id": context.right_device_id.value,
            "topology": context.topology,
            "structure_mode": context.structure_mode,
            "leader_device_id": None if context.leader_device_id is None else context.leader_device_id.value,
            "pair_id": context.pair_id,
            "slot": context.slot,
            "plan_id": context.plan_id,
            "source_fingerprint": context.source_fingerprint,
            "target_fingerprint": context.target_fingerprint,
            "config_fingerprint": context.config_fingerprint,
            "algorithm_version": context.algorithm_version,
        }
    if isinstance(context, PlaylistTaskContext):
        return {
            "v": PLAYLIST_PAYLOAD_VERSION,
            "device_id": context.device_id.value,
            "device_name": context.device_name,
            "device_kind": context.device_kind.value,
            "roots": [list(root) for root in context.roots],
            "excluded": [list(root) for root in context.excluded],
            "extensions": list(context.extensions),
            "max_file_bytes": context.max_file_bytes,
            "max_entries": context.max_entries,
            "fingerprint": context.fingerprint,
            "scope": context.scope,
        }
    if isinstance(context, CatalogTaskContext):
        return {
            "v": CATALOG_PAYLOAD_VERSION,
            "device_id": context.device_id.value,
            "device_name": context.device_name,
            "device_kind": context.device_kind.value,
            "roots": [list(root) for root in context.roots],
            "excluded": [list(root) for root in context.excluded],
            "audio_extensions": list(context.audio_extensions),
            "fast_hash_bytes": context.fast_hash_bytes,
            "full_hash_enabled": context.full_hash_enabled,
            "batch_size": context.batch_size,
            "max_cache_bytes": context.max_cache_bytes,
            "max_file_bytes": context.max_file_bytes,
            "fingerprint": context.fingerprint,
            "scope": context.scope,
            "tag_mode": context.tag_mode.value,
            "android_metadata_mode": context.android_metadata_mode.value,
            "android_metadata_max_bytes": context.android_metadata_max_bytes,
        }
    return {
        "v": PAYLOAD_VERSION,
        "device_id": context.device_id.value,
        "device_name": context.device_name,
        "device_kind": context.device_kind.value,
        "roots": [list(root) for root in context.roots],
        "excluded": [list(root) for root in context.excluded],
        "options": options_to_dict(context.options),
        "fingerprint": context.fingerprint,
        "scope": context.scope,
    }


def context_from_dict(
    data: dict[str, Any],
    *,
    kind: TaskKind,
) -> (
    TaskContext
    | CatalogTaskContext
    | PlaylistTaskContext
    | MatchingTaskContext
    | SyncTaskContext
    | PlaylistSyncTaskContext
    | FullSyncTaskContext
):
    """Rebuild the stored request context using the task kind and payload version."""
    version = data.get("v")
    if kind is TaskKind.FULL_SYNC:
        required = {
            "left_device_id",
            "right_device_id",
            "plan_id",
            "catalog_plan_id",
            "playlist_plan_id",
            "topology",
            "scope_policy",
            "slot",
            "pair_id",
            "playlist_pair_id",
        }
        if version != FULL_SYNC_PAYLOAD_VERSION or not required <= data.keys():
            raise InvalidTaskDataError(f"unsupported full-sync payload version: {version!r}")
        return FullSyncTaskContext(
            left_device_id=DeviceId(data["left_device_id"]),
            right_device_id=DeviceId(data["right_device_id"]),
            plan_id=data["plan_id"],
            catalog_plan_id=data["catalog_plan_id"],
            playlist_plan_id=data["playlist_plan_id"],
            topology=data["topology"],
            scope_policy=data["scope_policy"],
            slot=data["slot"],
            pair_id=data["pair_id"],
            playlist_pair_id=data["playlist_pair_id"],
        )
    if kind in (TaskKind.PLAYLIST_DISCOVER, TaskKind.PLAYLIST_SYNC_PLAN, TaskKind.PLAYLIST_SYNC_APPLY):
        required = {"left_device_id", "right_device_id", "pair_id", "plan_id", "save"}
        if version != PLAYLIST_SYNC_PAYLOAD_VERSION or not required <= data.keys():
            raise InvalidTaskDataError(f"unsupported playlist sync payload version: {version!r}")
        return PlaylistSyncTaskContext(
            left_device_id=DeviceId(data["left_device_id"]),
            right_device_id=DeviceId(data["right_device_id"]),
            pair_id=data["pair_id"],
            plan_id=data["plan_id"],
            save=data["save"],
        )
    if kind is TaskKind.MATCHING:
        required = {
            "local_device_id",
            "remote_device_id",
            "local_kind",
            "remote_kind",
            "pair_id",
            "pair_slot",
            "scope_fingerprint",
            "policy_fingerprint",
            "accept_score",
            "active_rule_count",
            "algorithm_version",
            "scope",
        }
        if version != MATCHING_PAYLOAD_VERSION or not required <= data.keys():
            raise InvalidTaskDataError(f"unsupported matching task payload version: {version!r}")
        return MatchingTaskContext(
            local_device_id=DeviceId(data["local_device_id"]),
            remote_device_id=DeviceId(data["remote_device_id"]),
            local_kind=DeviceKind(data["local_kind"]),
            remote_kind=DeviceKind(data["remote_kind"]),
            pair_id=data["pair_id"],
            pair_slot=data["pair_slot"],
            scope_fingerprint=data["scope_fingerprint"],
            policy_fingerprint=data["policy_fingerprint"],
            accept_score=data["accept_score"],
            active_rule_count=data["active_rule_count"],
            algorithm_version=data["algorithm_version"],
            scope=data["scope"],
        )
    if kind in (TaskKind.CATALOG_SYNC_PLAN, TaskKind.CATALOG_SYNC_APPLY):
        required = {
            "left_device_id",
            "right_device_id",
            "topology",
            "structure_mode",
            "leader_device_id",
            "pair_id",
            "slot",
            "plan_id",
            "source_fingerprint",
            "target_fingerprint",
            "config_fingerprint",
            "algorithm_version",
        }
        if version != SYNC_PAYLOAD_VERSION or not required <= data.keys():
            raise InvalidTaskDataError(f"unsupported sync task payload version: {version!r}")
        return SyncTaskContext(
            left_device_id=DeviceId(data["left_device_id"]),
            right_device_id=DeviceId(data["right_device_id"]),
            topology=data["topology"],
            structure_mode=data["structure_mode"],
            leader_device_id=None if data["leader_device_id"] is None else DeviceId(data["leader_device_id"]),
            pair_id=data["pair_id"],
            slot=data["slot"],
            plan_id=data["plan_id"],
            source_fingerprint=data["source_fingerprint"],
            target_fingerprint=data["target_fingerprint"],
            config_fingerprint=data["config_fingerprint"],
            algorithm_version=data["algorithm_version"],
        )
    if kind is TaskKind.PLAYLIST_SCAN:
        if version != PLAYLIST_PAYLOAD_VERSION or "extensions" not in data:
            raise InvalidTaskDataError(f"unsupported playlist task payload version: {version!r}")
        return PlaylistTaskContext(
            device_id=DeviceId(data["device_id"]),
            device_name=data["device_name"],
            device_kind=DeviceKind(data["device_kind"]),
            roots=tuple((slot, raw) for slot, raw in data["roots"]),
            excluded=tuple((slot, raw) for slot, raw in data["excluded"]),
            extensions=tuple(data["extensions"]),
            max_file_bytes=data["max_file_bytes"],
            max_entries=data["max_entries"],
            fingerprint=data["fingerprint"],
            scope=data["scope"],
        )
    if kind is TaskKind.CATALOG_SCAN:
        if version != CATALOG_PAYLOAD_VERSION or "audio_extensions" not in data:
            raise InvalidTaskDataError(f"unsupported catalog task payload version: {version!r}")
        return CatalogTaskContext(
            device_id=DeviceId(data["device_id"]),
            device_name=data["device_name"],
            device_kind=DeviceKind(data["device_kind"]),
            roots=tuple((slot, raw) for slot, raw in data["roots"]),
            excluded=tuple((slot, raw) for slot, raw in data["excluded"]),
            audio_extensions=tuple(data["audio_extensions"]),
            fast_hash_bytes=data["fast_hash_bytes"],
            full_hash_enabled=data["full_hash_enabled"],
            batch_size=data["batch_size"],
            max_cache_bytes=data["max_cache_bytes"],
            max_file_bytes=data["max_file_bytes"],
            fingerprint=data["fingerprint"],
            scope=data["scope"],
            tag_mode=TagMode(data.get("tag_mode", TagMode.NORMAL.value)),
            android_metadata_mode=AndroidMetadataMode(
                data.get("android_metadata_mode", AndroidMetadataMode.FULL.value)
            ),
            android_metadata_max_bytes=data.get(
                "android_metadata_max_bytes",
                DEFAULT_ANDROID_METADATA_MAX_BYTES,
            ),
        )
    _check_version(data)
    if "options" not in data:
        raise InvalidTaskDataError("device task payload has no options")
    return TaskContext(
        device_id=DeviceId(data["device_id"]),
        device_name=data["device_name"],
        device_kind=DeviceKind(data["device_kind"]),
        roots=tuple((slot, raw) for slot, raw in data["roots"]),
        excluded=tuple((slot, raw) for slot, raw in data["excluded"]),
        options=options_from_dict(data["options"]),
        fingerprint=data["fingerprint"],
        scope=data["scope"],
    )


def progress_to_dict(
    progress: TaskProgress
    | CatalogTaskProgress
    | PlaylistTaskProgress
    | MatchingTaskProgress
    | SyncTaskProgress
    | PlaylistSyncTaskProgress
    | FullSyncTaskProgress,
) -> dict[str, Any]:
    """Monotonic counters and the last observed path."""
    if isinstance(progress, FullSyncTaskProgress):
        return {
            "v": FULL_SYNC_PAYLOAD_VERSION,
            "actions_total": progress.actions_total,
            "completed": progress.completed,
            "failed": progress.failed,
            "uncertain": progress.uncertain,
            "catalog_copies_done": progress.catalog_copies_done,
            "playlist_writes_done": progress.playlist_writes_done,
            "purges_done": progress.purges_done,
            "unlinks_done": progress.unlinks_done,
            "deleted_tracks": progress.deleted_tracks,
        }
    if isinstance(progress, PlaylistSyncTaskProgress):
        return {
            "v": PLAYLIST_SYNC_PAYLOAD_VERSION,
            "pairs": progress.pairs_total,
            "blocked": progress.blocked_pairs,
            "writes": progress.writes_total,
            "done": progress.writes_done,
            "failed": progress.failed,
            "uncertain": progress.uncertain,
            "duplicates": progress.duplicates_reported,
            "removed": progress.duplicates_removed,
        }
    if isinstance(progress, MatchingTaskProgress):
        return {
            "v": MATCHING_PAYLOAD_VERSION,
            "local_loaded": progress.local_loaded,
            "remote_loaded": progress.remote_loaded,
            "rule_checks": progress.rule_checks,
            "candidate_pairs": progress.candidate_pairs,
            "accepted": progress.accepted,
            "rejected": progress.rejected,
            "unmatched_local": progress.unmatched_local,
            "unmatched_remote": progress.unmatched_remote,
        }
    if isinstance(progress, SyncTaskProgress):
        return {
            "v": SYNC_PAYLOAD_VERSION,
            "actions_total": progress.actions_total,
            "completed": progress.completed,
            "failed": progress.failed,
            "uncertain": progress.uncertain,
            "conflicts": progress.conflicts,
        }
    if isinstance(progress, PlaylistTaskProgress):
        return {
            "v": PLAYLIST_PAYLOAD_VERSION,
            "scanned": progress.scanned,
            "candidates": progress.candidates,
            "processed": progress.processed,
            "created": progress.created,
            "updated": progress.updated,
            "skipped": progress.skipped,
            "entries_resolved": progress.entries_resolved,
            "entries_skipped": progress.entries_skipped,
            "path": progress.path,
        }
    if isinstance(progress, CatalogTaskProgress):
        return {
            "v": CATALOG_PAYLOAD_VERSION,
            "scanned": progress.scanned,
            "eligible": progress.eligible,
            "processed": progress.processed,
            "created": progress.created,
            "updated": progress.updated,
            "skipped": progress.skipped,
            "metadata_errors": progress.metadata_errors,
            "hash_errors": progress.hash_errors,
            "path": progress.path,
        }
    return {
        "v": PAYLOAD_VERSION,
        "directories": progress.directories,
        "files": progress.files,
        "issues": progress.issues,
        "root": progress.root,
        "path": progress.path,
    }


def progress_from_dict(
    data: dict[str, Any],
    *,
    kind: TaskKind,
) -> (
    TaskProgress
    | CatalogTaskProgress
    | PlaylistTaskProgress
    | MatchingTaskProgress
    | SyncTaskProgress
    | PlaylistSyncTaskProgress
    | FullSyncTaskProgress
):
    """Rebuild a progress payload using the task kind and payload version."""
    version = data.get("v")
    if kind is TaskKind.FULL_SYNC:
        required = {
            "actions_total",
            "completed",
            "failed",
            "uncertain",
            "catalog_copies_done",
            "playlist_writes_done",
            "purges_done",
            "unlinks_done",
            "deleted_tracks",
        }
        if version != FULL_SYNC_PAYLOAD_VERSION or not required <= data.keys():
            raise InvalidTaskDataError(f"unsupported full-sync payload version: {version!r}")
        return FullSyncTaskProgress(
            actions_total=data["actions_total"],
            completed=data["completed"],
            failed=data["failed"],
            uncertain=data["uncertain"],
            catalog_copies_done=data["catalog_copies_done"],
            playlist_writes_done=data["playlist_writes_done"],
            purges_done=data["purges_done"],
            unlinks_done=data["unlinks_done"],
            deleted_tracks=data["deleted_tracks"],
        )
    if kind in (TaskKind.PLAYLIST_DISCOVER, TaskKind.PLAYLIST_SYNC_PLAN, TaskKind.PLAYLIST_SYNC_APPLY):
        required = {"pairs", "blocked", "writes", "done", "failed", "uncertain", "duplicates", "removed"}
        if version != PLAYLIST_SYNC_PAYLOAD_VERSION or not required <= data.keys():
            raise InvalidTaskDataError(f"unsupported playlist sync payload version: {version!r}")
        return PlaylistSyncTaskProgress(
            pairs_total=data["pairs"],
            pairs_done=0,
            writes_total=data["writes"],
            writes_done=data["done"],
            blocked_pairs=data["blocked"],
            duplicates_reported=data["duplicates"],
            duplicates_removed=data["removed"],
            failed=data["failed"],
            uncertain=data["uncertain"],
        )
    if kind is TaskKind.MATCHING:
        required = {
            "local_loaded",
            "remote_loaded",
            "rule_checks",
            "candidate_pairs",
            "accepted",
            "rejected",
            "unmatched_local",
            "unmatched_remote",
        }
        if version != MATCHING_PAYLOAD_VERSION or not required <= data.keys():
            raise InvalidTaskDataError(f"unsupported matching task payload version: {version!r}")
        return MatchingTaskProgress(
            local_loaded=data["local_loaded"],
            remote_loaded=data["remote_loaded"],
            rule_checks=data["rule_checks"],
            candidate_pairs=data["candidate_pairs"],
            accepted=data["accepted"],
            rejected=data["rejected"],
            unmatched_local=data["unmatched_local"],
            unmatched_remote=data["unmatched_remote"],
        )
    if kind in (TaskKind.CATALOG_SYNC_PLAN, TaskKind.CATALOG_SYNC_APPLY):
        if version != SYNC_PAYLOAD_VERSION:
            raise InvalidTaskDataError(f"unsupported sync task payload version: {version!r}")
        return SyncTaskProgress(
            actions_total=data["actions_total"],
            completed=data["completed"],
            failed=data["failed"],
            uncertain=data["uncertain"],
            conflicts=data["conflicts"],
        )
    if kind is TaskKind.PLAYLIST_SCAN:
        if version != PLAYLIST_PAYLOAD_VERSION or "candidates" not in data:
            raise InvalidTaskDataError(f"unsupported playlist task payload version: {version!r}")
        return PlaylistTaskProgress(
            scanned=data["scanned"],
            candidates=data["candidates"],
            processed=data["processed"],
            created=data["created"],
            updated=data["updated"],
            skipped=data["skipped"],
            entries_resolved=data["entries_resolved"],
            entries_skipped=data["entries_skipped"],
            path=data["path"],
        )
    if kind is TaskKind.CATALOG_SCAN:
        if version != CATALOG_PAYLOAD_VERSION or "eligible" not in data:
            raise InvalidTaskDataError(f"unsupported catalog task payload version: {version!r}")
        return CatalogTaskProgress(
            scanned=data["scanned"],
            eligible=data["eligible"],
            processed=data["processed"],
            created=data["created"],
            updated=data["updated"],
            skipped=data["skipped"],
            metadata_errors=data["metadata_errors"],
            hash_errors=data["hash_errors"],
            path=data["path"],
        )
    _check_version(data)
    if "directories" not in data:
        raise InvalidTaskDataError("device task payload has no directory counters")
    return TaskProgress(
        directories=data["directories"],
        files=data["files"],
        issues=data["issues"],
        root=data["root"],
        path=data["path"],
    )


def summary_to_dict(
    summary: TaskSummary
    | CatalogTaskSummary
    | PlaylistTaskSummary
    | MatchingTaskSummary
    | SyncTaskSummary
    | PlaylistSyncTaskSummary
    | FullSyncTaskSummary,
) -> dict[str, Any]:
    """Final counters with bounded diagnostics."""
    if isinstance(summary, FullSyncTaskSummary):
        return {
            "v": FULL_SYNC_PAYLOAD_VERSION,
            "actions_total": summary.actions_total,
            "completed": summary.completed,
            "failed": summary.failed,
            "uncertain": summary.uncertain,
            "complete": summary.complete,
            "partial": summary.partial,
            "duration_seconds": summary.duration_seconds,
            "catalog_copies_done": summary.catalog_copies_done,
            "playlist_writes_done": summary.playlist_writes_done,
            "purges_done": summary.purges_done,
            "unlinks_done": summary.unlinks_done,
            "deleted_tracks": summary.deleted_tracks,
            "merged_tracks": summary.merged_tracks,
            "preserved_tracks": summary.preserved_tracks,
            "plan_id": summary.plan_id,
            "warnings": [
                {"code": item.code, "severity": item.severity, "message": item.message} for item in summary.warnings
            ],
            "dropped_diagnostics": summary.dropped_diagnostics,
            "blocked": summary.blocked,
            "requires_new_plan": summary.requires_new_plan,
            "failed_action_ids": list(summary.failed_action_ids),
            "uncertain_action_ids": list(summary.uncertain_action_ids),
            "diagnostics": [
                {"path": item.path, "kind": item.kind, "message": item.message} for item in summary.diagnostics
            ],
        }
    if isinstance(summary, PlaylistSyncTaskSummary):
        return {
            "v": PLAYLIST_SYNC_PAYLOAD_VERSION,
            "pairs": summary.pairs_total,
            "blocked": summary.blocked_pairs,
            "writes": summary.writes_total,
            "done": summary.writes_done,
            "failed": summary.failed,
            "uncertain": summary.uncertain,
            "duplicates": summary.duplicates_reported,
            "removed": summary.duplicates_removed,
            "complete": summary.complete,
            "requires_new_plan": summary.requires_new_plan,
            "duration_seconds": summary.duration_seconds,
            "dropped_diagnostics": summary.dropped_diagnostics,
            "diagnostics": [
                {
                    "code": item.code,
                    "device_id": item.device_id,
                    "line": item.line,
                    "message": item.message,
                }
                for item in summary.diagnostics
            ],
        }
    if isinstance(summary, MatchingTaskSummary):
        return {
            "v": MATCHING_PAYLOAD_VERSION,
            "local_loaded": summary.local_loaded,
            "remote_loaded": summary.remote_loaded,
            "rule_checks": summary.rule_checks,
            "candidate_pairs": summary.candidate_pairs,
            "accepted": summary.accepted,
            "rejected": summary.rejected,
            "unmatched_local": summary.unmatched_local,
            "unmatched_remote": summary.unmatched_remote,
            "complete": summary.complete,
            "duration_seconds": summary.duration_seconds,
            "dropped_diagnostics": summary.dropped_diagnostics,
            "diagnostics": [
                {"path": item.path, "kind": item.kind, "message": item.message} for item in summary.diagnostics
            ],
        }
    if isinstance(summary, SyncTaskSummary):
        return {
            "v": SYNC_PAYLOAD_VERSION,
            "actions_total": summary.actions_total,
            "completed": summary.completed,
            "failed": summary.failed,
            "uncertain": summary.uncertain,
            "conflicts": summary.conflicts,
            "complete": summary.complete,
            "duration_seconds": summary.duration_seconds,
            "dropped_diagnostics": summary.dropped_diagnostics,
            "diagnostics": [
                {"path": item.path, "kind": item.kind, "message": item.message} for item in summary.diagnostics
            ],
            "plan_id": summary.plan_id,
            "plan_fingerprint": summary.plan_fingerprint,
            "delete_previews": list(summary.delete_previews),
            "blocked": summary.blocked,
            "requires_new_plan": summary.requires_new_plan,
        }
    if isinstance(summary, PlaylistTaskSummary):
        return {
            "v": PLAYLIST_PAYLOAD_VERSION,
            "scanned": summary.scanned,
            "candidates": summary.candidates,
            "processed": summary.processed,
            "created": summary.created,
            "updated": summary.updated,
            "skipped": summary.skipped,
            "entries_resolved": summary.entries_resolved,
            "entries_skipped": summary.entries_skipped,
            "enumeration_complete": summary.enumeration_complete,
            "complete": summary.complete,
            "duration_seconds": summary.duration_seconds,
            "dropped_diagnostics": summary.dropped_diagnostics,
            "diagnostics": [
                {
                    "code": item.code,
                    "path": item.path,
                    "line": item.line,
                    "message": item.message,
                }
                for item in summary.diagnostics
            ],
        }
    if isinstance(summary, CatalogTaskSummary):
        return {
            "v": CATALOG_PAYLOAD_VERSION,
            "scanned": summary.scanned,
            "eligible": summary.eligible,
            "processed": summary.processed,
            "created": summary.created,
            "updated": summary.updated,
            "skipped": summary.skipped,
            "metadata_errors": summary.metadata_errors,
            "hash_errors": summary.hash_errors,
            "complete": summary.complete,
            "duration_seconds": summary.duration_seconds,
            "dropped_diagnostics": summary.dropped_diagnostics,
            "diagnostics": [
                {"path": item.path, "kind": item.kind, "message": item.message} for item in summary.diagnostics
            ],
        }
    return {
        "v": PAYLOAD_VERSION,
        "directories": summary.directories,
        "files": summary.files,
        "issues": summary.issues,
        "complete": summary.complete,
        "duration_seconds": summary.duration_seconds,
        "dropped_diagnostics": summary.dropped_diagnostics,
        "diagnostics": [
            {"path": item.path, "kind": item.kind, "message": item.message} for item in summary.diagnostics
        ],
    }


def summary_from_dict(
    data: dict[str, Any],
    *,
    kind: TaskKind,
) -> (
    TaskSummary
    | CatalogTaskSummary
    | PlaylistTaskSummary
    | MatchingTaskSummary
    | SyncTaskSummary
    | PlaylistSyncTaskSummary
    | FullSyncTaskSummary
):
    """Rebuild a summary payload using the task kind and payload version."""
    version = data.get("v")
    if kind is TaskKind.FULL_SYNC:
        required = {
            "actions_total",
            "completed",
            "failed",
            "uncertain",
            "complete",
            "partial",
            "duration_seconds",
            "catalog_copies_done",
            "playlist_writes_done",
            "purges_done",
            "unlinks_done",
            "deleted_tracks",
            "preserved_tracks",
            "plan_id",
            "warnings",
            "dropped_diagnostics",
            "blocked",
            "requires_new_plan",
            "failed_action_ids",
            "uncertain_action_ids",
            "diagnostics",
        }
        if version != FULL_SYNC_PAYLOAD_VERSION or not required <= data.keys():
            raise InvalidTaskDataError(f"unsupported full-sync payload version: {version!r}")
        return FullSyncTaskSummary(
            actions_total=data["actions_total"],
            completed=data["completed"],
            failed=data["failed"],
            uncertain=data["uncertain"],
            complete=data["complete"],
            partial=data["partial"],
            duration_seconds=data["duration_seconds"],
            catalog_copies_done=data["catalog_copies_done"],
            playlist_writes_done=data["playlist_writes_done"],
            purges_done=data["purges_done"],
            unlinks_done=data["unlinks_done"],
            deleted_tracks=data["deleted_tracks"],
            merged_tracks=data.get("merged_tracks", 0),
            preserved_tracks=data["preserved_tracks"],
            plan_id=data["plan_id"],
            warnings=tuple(
                FullSyncTaskWarning(
                    code=item["code"],
                    severity=item["severity"],
                    message=item["message"],
                )
                for item in data["warnings"]
            ),
            diagnostics=tuple(
                TaskDiagnostic(path=item["path"], kind=item["kind"], message=item["message"])
                for item in data["diagnostics"]
            ),
            dropped_diagnostics=data["dropped_diagnostics"],
            blocked=data["blocked"],
            requires_new_plan=data["requires_new_plan"],
            failed_action_ids=tuple(data["failed_action_ids"]),
            uncertain_action_ids=tuple(data["uncertain_action_ids"]),
        )
    if kind in (TaskKind.PLAYLIST_DISCOVER, TaskKind.PLAYLIST_SYNC_PLAN, TaskKind.PLAYLIST_SYNC_APPLY):
        required = {
            "pairs",
            "blocked",
            "writes",
            "done",
            "failed",
            "uncertain",
            "duplicates",
            "removed",
            "complete",
            "requires_new_plan",
            "duration_seconds",
            "dropped_diagnostics",
            "diagnostics",
        }
        if version != PLAYLIST_SYNC_PAYLOAD_VERSION or not required <= data.keys():
            raise InvalidTaskDataError(f"unsupported playlist sync payload version: {version!r}")
        return PlaylistSyncTaskSummary(
            pairs_total=data["pairs"],
            pairs_done=0,
            writes_total=data["writes"],
            writes_done=data["done"],
            blocked_pairs=data["blocked"],
            duplicates_reported=data["duplicates"],
            duplicates_removed=data["removed"],
            merge_removed=0,
            complete=data["complete"],
            duration_seconds=data["duration_seconds"],
            requires_new_plan=data["requires_new_plan"],
            failed=data["failed"],
            uncertain=data["uncertain"],
            dropped_diagnostics=data["dropped_diagnostics"],
            diagnostics=tuple(
                PlaylistSyncDiagnostic(
                    code=item["code"],
                    device_id=item["device_id"],
                    line=item["line"],
                    message=item["message"],
                )
                for item in data["diagnostics"]
            ),
        )
    if kind is TaskKind.MATCHING:
        required = {
            "local_loaded",
            "remote_loaded",
            "rule_checks",
            "candidate_pairs",
            "accepted",
            "rejected",
            "unmatched_local",
            "unmatched_remote",
            "complete",
            "duration_seconds",
            "dropped_diagnostics",
            "diagnostics",
        }
        if version != MATCHING_PAYLOAD_VERSION or not required <= data.keys():
            raise InvalidTaskDataError(f"unsupported matching task payload version: {version!r}")
        return MatchingTaskSummary(
            local_loaded=data["local_loaded"],
            remote_loaded=data["remote_loaded"],
            rule_checks=data["rule_checks"],
            candidate_pairs=data["candidate_pairs"],
            accepted=data["accepted"],
            rejected=data["rejected"],
            unmatched_local=data["unmatched_local"],
            unmatched_remote=data["unmatched_remote"],
            complete=data["complete"],
            duration_seconds=data["duration_seconds"],
            dropped_diagnostics=data["dropped_diagnostics"],
            diagnostics=tuple(
                TaskDiagnostic(path=item["path"], kind=item["kind"], message=item["message"])
                for item in data["diagnostics"]
            ),
        )
    if kind in (TaskKind.CATALOG_SYNC_PLAN, TaskKind.CATALOG_SYNC_APPLY):
        if version != SYNC_PAYLOAD_VERSION:
            raise InvalidTaskDataError(f"unsupported sync task payload version: {version!r}")
        return SyncTaskSummary(
            actions_total=data["actions_total"],
            completed=data["completed"],
            failed=data["failed"],
            uncertain=data["uncertain"],
            conflicts=data["conflicts"],
            complete=data["complete"],
            duration_seconds=data["duration_seconds"],
            dropped_diagnostics=data.get("dropped_diagnostics", 0),
            diagnostics=tuple(
                TaskDiagnostic(path=item["path"], kind=item["kind"], message=item["message"])
                for item in data["diagnostics"]
            ),
            plan_id=data.get("plan_id"),
            plan_fingerprint=data.get("plan_fingerprint"),
            delete_previews=tuple(data.get("delete_previews", ())),
            blocked=bool(data.get("blocked", False)),
            requires_new_plan=bool(data.get("requires_new_plan", False)),
        )
    if kind is TaskKind.PLAYLIST_SCAN:
        if version != PLAYLIST_PAYLOAD_VERSION or "candidates" not in data:
            raise InvalidTaskDataError(f"unsupported playlist task payload version: {version!r}")
        return PlaylistTaskSummary(
            scanned=data["scanned"],
            candidates=data["candidates"],
            processed=data["processed"],
            created=data["created"],
            updated=data["updated"],
            skipped=data["skipped"],
            entries_resolved=data["entries_resolved"],
            entries_skipped=data["entries_skipped"],
            enumeration_complete=data["enumeration_complete"],
            complete=data["complete"],
            duration_seconds=data["duration_seconds"],
            dropped_diagnostics=data["dropped_diagnostics"],
            diagnostics=tuple(
                PlaylistTaskDiagnostic(
                    code=item["code"],
                    path=item["path"],
                    line=item["line"],
                    message=item["message"],
                )
                for item in data["diagnostics"]
            ),
        )
    diagnostics = tuple(
        TaskDiagnostic(path=item["path"], kind=item["kind"], message=item["message"]) for item in data["diagnostics"]
    )
    if kind is TaskKind.CATALOG_SCAN:
        if version != CATALOG_PAYLOAD_VERSION or "eligible" not in data:
            raise InvalidTaskDataError(f"unsupported catalog task payload version: {version!r}")
        return CatalogTaskSummary(
            scanned=data["scanned"],
            eligible=data["eligible"],
            processed=data["processed"],
            created=data["created"],
            updated=data["updated"],
            skipped=data["skipped"],
            metadata_errors=data["metadata_errors"],
            hash_errors=data["hash_errors"],
            complete=data["complete"],
            duration_seconds=data["duration_seconds"],
            dropped_diagnostics=data["dropped_diagnostics"],
            diagnostics=diagnostics,
        )
    _check_version(data)
    if "directories" not in data:
        raise InvalidTaskDataError("device task payload has no directory counters")
    return TaskSummary(
        directories=data["directories"],
        files=data["files"],
        issues=data["issues"],
        complete=data["complete"],
        duration_seconds=data["duration_seconds"],
        dropped_diagnostics=data["dropped_diagnostics"],
        diagnostics=diagnostics,
    )


def error_to_dict(error: TaskError) -> dict[str, Any]:
    """Structured error without any traceback."""
    return {"v": PAYLOAD_VERSION, "code": error.code, "message": error.message}


def error_from_dict(data: dict[str, Any]) -> TaskError:
    """Rebuild a structured error payload."""
    _check_version(data)
    return TaskError(code=data["code"], message=data["message"])


def record_to_dict(record: TaskRecord) -> dict[str, Any]:
    """Full record for CLI JSON output."""
    return {
        "task_id": record.task_id.value,
        "kind": record.kind.value,
        "device_id": record.device_id.value,
        "state": record.state.value,
        "version": record.version,
        "created_at": _dt(record.created_at),
        "started_at": _dt(record.started_at),
        "finished_at": _dt(record.finished_at),
        "updated_at": _dt(record.updated_at),
        "complete": record.complete,
        "context": context_to_dict(record.context),
        "progress": None if record.progress is None else progress_to_dict(record.progress),
        "summary": None if record.summary is None else summary_to_dict(record.summary),
        "error": None if record.error is None else error_to_dict(record.error),
    }


def event_to_dict(event: TaskEvent) -> dict[str, Any]:
    """One journal event for CLI JSON output."""
    return {
        "task_id": event.task_id.value,
        "sequence": event.sequence,
        "timestamp": _dt(event.timestamp),
        "type": event.event_type.value,
        "payload": dict(event.payload),
    }


def hash_to_dict(value: FileHash | None) -> dict[str, Any] | None:
    """Typed hash descriptor with its actual coverage."""
    if value is None:
        return None
    return {
        "algorithm": value.algorithm,
        "version": value.version,
        "digest": value.digest,
        "hashed_bytes": value.hashed_bytes,
        "prefix_bytes": value.prefix_bytes,
    }


def location_observation_to_dict(observation: TrackLocationObservation | None) -> dict[str, Any] | None:
    """Last observed file facts of one location; legacy rows stay unknown."""
    if observation is None:
        return None
    return {
        "size": observation.size,
        "modified_at": observation.modified_at.isoformat(),
        "last_observed_at": observation.last_observed_at.isoformat(),
        "source_task_id": observation.source_task_id,
        "fast_hash": hash_to_dict(observation.fast_hash),
        "full_hash": hash_to_dict(observation.full_hash),
    }


def track_to_dict(track: Track) -> dict[str, Any]:
    """Full catalog view: metadata, stable identity and location observations."""
    observations = {item.location: item for item in track.observations}
    locations: list[dict[str, Any]] | None = None
    if track.locations is not None:
        locations = [
            {
                "device_id": location.device_id.value,
                "raw_path": location.raw_path,
                "observation": location_observation_to_dict(observations.get(location)),
            }
            for location in sorted(track.locations, key=lambda item: (item.device_id.value, item.raw_path))
        ]
    return {
        "track_id": track.track_id.value,
        "filename": track.filename,
        "duration": track.duration.value,
        "deleted": track.is_deleted,
        "tags": {
            "artist": track.tags.artist,
            "title": track.tags.title,
            "album": track.tags.album,
            "album_artist": track.tags.album_artist,
            "year": track.tags.year,
            "track_number": track.tags.track_number,
            "disc_number": track.tags.disc_number,
            "bitrate": track.tags.bitrate,
            "format": None if track.tags.format is None else track.tags.format.value,
        },
        "raw_tags": {key: list(values) for key, values in track.tags.raw_tags},
        "locations": locations,
        "hash_availability": {
            "fast": any(item.fast_hash is not None for item in track.observations),
            "full": any(item.full_hash is not None for item in track.observations),
        },
    }


def playlist_header_to_dict(header: PlaylistHeader) -> dict[str, Any]:
    """List/show representation of one physical playlist copy."""
    return {
        "playlist_id": header.playlist_id.value,
        "device_id": header.device_id.value,
        "name": header.name,
        "filename": header.filename,
        "format": header.format.value,
        "raw_path": header.raw_path,
        "relative_path": header.relative_path,
        "track_count": header.track_count,
    }


def playlist_entry_to_dict(entry: PlaylistEntryView) -> dict[str, Any]:
    """One saved playlist position and its resolved track id."""
    return {"position": entry.position, "track_id": entry.track_id.value}


def playlist_details_to_dict(details: PlaylistDetails) -> dict[str, Any]:
    """Header plus ordered entries; no track metadata is loaded."""
    payload = playlist_header_to_dict(details.header)
    payload["entries"] = [playlist_entry_to_dict(entry) for entry in details.entries]
    return payload


def root_to_dict(root: DeviceRoot) -> dict[str, str]:
    """One root mapping for device cards."""
    return {"slot": root.slot, "path": root.raw}


def card_to_dict(card: DeviceCard) -> dict[str, Any]:
    """Device card for CLI JSON output."""
    entry = card.entry
    return {
        "id": entry.device_id.value,
        "name": entry.name,
        "kind": entry.kind.value,
        "enabled": entry.enabled,
        "roots": [root_to_dict(root) for root in entry.roots],
        "excluded": [root_to_dict(root) for root in entry.excluded],
        "target_root": None if entry.target_root is None else root_to_dict(entry.target_root),
        "serial": entry.serial,
        "options": options_to_dict(entry.options),
        "fingerprint": entry.fingerprint,
        "runnable": card.runnable,
        "unavailable_reason": card.unavailable_reason,
        "config_error": entry.config_error,
        "availability": card.availability.value,
        "last_scan": None if card.last_scan is None else record_to_dict(card.last_scan),
    }
