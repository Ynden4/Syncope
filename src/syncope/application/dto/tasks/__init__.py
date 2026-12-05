"""Task journal DTOs: identity, state machine, records, progress and summaries (ADR-0026).

The package preserves the historical `syncope.application.dto.tasks` import
surface while splitting kind-specific payloads into narrow modules.
"""

from __future__ import annotations

from syncope.application.dto.tasks.base import (
    CATALOG_PAYLOAD_VERSION,
    FULL_SYNC_PAYLOAD_VERSION,
    MATCHING_PAYLOAD_VERSION,
    MAX_CATALOG_BATCH,
    MAX_DIAGNOSTICS,
    MAX_ERROR_MESSAGE_LENGTH,
    MAX_MESSAGE_LENGTH,
    MAX_PAGE_SIZE,
    PAYLOAD_VERSION,
    PLAYLIST_PAYLOAD_VERSION,
    PLAYLIST_SYNC_PAYLOAD_VERSION,
    SYNC_PAYLOAD_VERSION,
    TaskContext,
    TaskCursor,
    TaskDiagnostic,
    TaskError,
    TaskEvent,
    TaskEventDraft,
    TaskEventType,
    TaskId,
    TaskKind,
    TaskPage,
    TaskProgress,
    TaskState,
    TaskSummary,
    bounded_text,
    ensure_transition,
    ensure_utc,
    escape_control,
)
from syncope.application.dto.tasks.catalog import (
    CatalogTaskContext,
    CatalogTaskProgress,
    CatalogTaskSummary,
)
from syncope.application.dto.tasks.full_sync import (
    FullSyncTaskContext,
    FullSyncTaskProgress,
    FullSyncTaskSummary,
    FullSyncTaskWarning,
)
from syncope.application.dto.tasks.matching import (
    MatchingTaskContext,
    MatchingTaskProgress,
    MatchingTaskSummary,
)
from syncope.application.dto.tasks.playlist import (
    PlaylistTaskContext,
    PlaylistTaskDiagnostic,
    PlaylistTaskProgress,
    PlaylistTaskSummary,
)
from syncope.application.dto.tasks.playlist_sync import (
    PlaylistDiscoveryTaskContext,
    PlaylistDiscoveryTaskProgress,
    PlaylistDiscoveryTaskSummary,
    PlaylistSyncDiagnostic,
    PlaylistSyncTaskContext,
    PlaylistSyncTaskProgress,
    PlaylistSyncTaskSummary,
)
from syncope.application.dto.tasks.record import TaskRecord
from syncope.application.dto.tasks.sync import SyncTaskContext, SyncTaskProgress, SyncTaskSummary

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
