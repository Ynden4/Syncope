"""Task journal DTOs: identity, state machine, records, progress and summaries (ADR-0026).

The package preserves the historical `syncope.application.dto.tasks` import
surface while splitting kind-specific payloads into narrow modules.
"""

from __future__ import annotations

import importlib
from typing import Any

_BY_MODULE: dict[str, tuple[str, ...]] = {
    "base": (
        "CATALOG_PAYLOAD_VERSION",
        "FULL_SYNC_PAYLOAD_VERSION",
        "MATCHING_PAYLOAD_VERSION",
        "MAX_CATALOG_BATCH",
        "MAX_DIAGNOSTICS",
        "MAX_ERROR_MESSAGE_LENGTH",
        "MAX_MESSAGE_LENGTH",
        "MAX_PAGE_SIZE",
        "PAYLOAD_VERSION",
        "PLAYLIST_PAYLOAD_VERSION",
        "PLAYLIST_SYNC_PAYLOAD_VERSION",
        "SYNC_PAYLOAD_VERSION",
        "TaskContext",
        "TaskCursor",
        "TaskDiagnostic",
        "TaskError",
        "TaskEvent",
        "TaskEventDraft",
        "TaskEventType",
        "TaskId",
        "TaskKind",
        "TaskPage",
        "TaskProgress",
        "TaskState",
        "TaskSummary",
        "bounded_text",
        "ensure_transition",
        "ensure_utc",
        "escape_control",
    ),
    "catalog": ("CatalogTaskContext", "CatalogTaskProgress", "CatalogTaskSummary"),
    "full_sync": (
        "FullSyncTaskContext",
        "FullSyncTaskProgress",
        "FullSyncTaskSummary",
        "FullSyncTaskWarning",
    ),
    "matching": ("MatchingTaskContext", "MatchingTaskProgress", "MatchingTaskSummary"),
    "playlist": (
        "PlaylistTaskContext",
        "PlaylistTaskDiagnostic",
        "PlaylistTaskProgress",
        "PlaylistTaskSummary",
    ),
    "playlist_sync": (
        "PlaylistDiscoveryTaskContext",
        "PlaylistDiscoveryTaskProgress",
        "PlaylistDiscoveryTaskSummary",
        "PlaylistSyncDiagnostic",
        "PlaylistSyncTaskContext",
        "PlaylistSyncTaskProgress",
        "PlaylistSyncTaskSummary",
    ),
    "record": ("TaskRecord",),
    "sync": ("SyncTaskContext", "SyncTaskProgress", "SyncTaskSummary"),
}

_LAZY_EXPORTS: dict[str, str] = {name: f"{__name__}.{module}" for module, names in _BY_MODULE.items() for name in names}


def __getattr__(name: str) -> Any:
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


__all__ = [
    "CATALOG_PAYLOAD_VERSION",
    "FULL_SYNC_PAYLOAD_VERSION",
    "MATCHING_PAYLOAD_VERSION",
    "MAX_CATALOG_BATCH",
    "MAX_DIAGNOSTICS",
    "MAX_ERROR_MESSAGE_LENGTH",
    "MAX_MESSAGE_LENGTH",
    "MAX_PAGE_SIZE",
    "PAYLOAD_VERSION",
    "PLAYLIST_PAYLOAD_VERSION",
    "PLAYLIST_SYNC_PAYLOAD_VERSION",
    "SYNC_PAYLOAD_VERSION",
    "CatalogTaskContext",
    "CatalogTaskProgress",
    "CatalogTaskSummary",
    "FullSyncTaskContext",
    "FullSyncTaskProgress",
    "FullSyncTaskSummary",
    "FullSyncTaskWarning",
    "MatchingTaskContext",
    "MatchingTaskProgress",
    "MatchingTaskSummary",
    "PlaylistDiscoveryTaskContext",
    "PlaylistDiscoveryTaskProgress",
    "PlaylistDiscoveryTaskSummary",
    "PlaylistSyncDiagnostic",
    "PlaylistSyncTaskContext",
    "PlaylistSyncTaskProgress",
    "PlaylistSyncTaskSummary",
    "PlaylistTaskContext",
    "PlaylistTaskDiagnostic",
    "PlaylistTaskProgress",
    "PlaylistTaskSummary",
    "SyncTaskContext",
    "SyncTaskProgress",
    "SyncTaskSummary",
    "TaskContext",
    "TaskCursor",
    "TaskDiagnostic",
    "TaskError",
    "TaskEvent",
    "TaskEventDraft",
    "TaskEventType",
    "TaskId",
    "TaskKind",
    "TaskPage",
    "TaskProgress",
    "TaskRecord",
    "TaskState",
    "TaskSummary",
    "bounded_text",
    "ensure_transition",
    "ensure_utc",
    "escape_control",
]
