"""Versioned JSON serialization of task DTOs (ADR-0026).

Used by the SQL mapper and by the CLI `--json` output. Payloads carry an
explicit version; unknown versions are rejected instead of being misread.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from syncope.application.dto.devices import AdbScanOptions, DeviceCard, ScanOptions
from syncope.application.dto.tasks import (
    CATALOG_PAYLOAD_VERSION,
    PAYLOAD_VERSION,
    CatalogTaskContext,
    CatalogTaskProgress,
    CatalogTaskSummary,
    TaskContext,
    TaskDiagnostic,
    TaskError,
    TaskEvent,
    TaskProgress,
    TaskRecord,
    TaskSummary,
)
from syncope.application.errors import InvalidTaskDataError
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


def context_to_dict(context: TaskContext | CatalogTaskContext) -> dict[str, Any]:
    """Request context: device, root mapping, options and config fingerprint."""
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


def context_from_dict(data: dict[str, Any]) -> TaskContext | CatalogTaskContext:
    """Rebuild the stored request context; v1 and v2 are decoded explicitly."""
    version = data.get("v")
    if version == CATALOG_PAYLOAD_VERSION:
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
        )
    _check_version(data)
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


def progress_to_dict(progress: TaskProgress | CatalogTaskProgress) -> dict[str, Any]:
    """Monotonic counters and the last observed path."""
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


def progress_from_dict(data: dict[str, Any]) -> TaskProgress | CatalogTaskProgress:
    """Rebuild a progress payload."""
    if data.get("v") == CATALOG_PAYLOAD_VERSION:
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
    return TaskProgress(
        directories=data["directories"],
        files=data["files"],
        issues=data["issues"],
        root=data["root"],
        path=data["path"],
    )


def summary_to_dict(summary: TaskSummary | CatalogTaskSummary) -> dict[str, Any]:
    """Final counters with bounded diagnostics."""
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


def summary_from_dict(data: dict[str, Any]) -> TaskSummary | CatalogTaskSummary:
    """Rebuild a summary payload."""
    diagnostics = tuple(
        TaskDiagnostic(path=item["path"], kind=item["kind"], message=item["message"]) for item in data["diagnostics"]
    )
    if data.get("v") == CATALOG_PAYLOAD_VERSION:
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
        "locations": locations,
        "hash_availability": {
            "fast": any(item.fast_hash is not None for item in track.observations),
            "full": any(item.full_hash is not None for item in track.observations),
        },
    }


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
