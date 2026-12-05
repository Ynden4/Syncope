"""Application services for dry and physical catalog synchronization."""

from syncope.application.catalog_sync.codec import (
    InvalidSyncPlanError,
    compute_plan_fingerprint,
    decode_plan,
    encode_plan,
    unpromoted_delete_previews,
)
from syncope.application.catalog_sync.delete_executor import (
    SyncDeleteExecutor,
    SyncDeleteFailedError,
    SyncDeleteUncertainError,
)
from syncope.application.catalog_sync.executor import (
    SyncDeleteStep,
    SyncExecutionError,
    SyncExecutionResult,
    SyncExecutor,
    SyncStep,
    SyncStepState,
)
from syncope.application.catalog_sync.planner import SyncPlanner, SyncPlanningError, snapshot_fingerprint
from syncope.application.catalog_sync.ports import (
    FlatProofDeviceProtocol,
    LegacySyncSnapshotProviderProtocol,
    StoredSyncPlan,
    SyncDeletePreparationProtocol,
    SyncEvidenceError,
    SyncPlanRepositoryProtocol,
    SyncRecoveryObservation,
    SyncStepRecord,
    SyncTaskExecutorProtocol,
)
from syncope.application.catalog_sync.scope import resolve_sync_scope
from syncope.application.catalog_sync.scope_planner import ScopeSnapshotProvider, plan_scope
from syncope.application.catalog_sync.scope_projection import plan_to_dict
from syncope.application.catalog_sync.service import SyncService, TransportSnapshotProvider
from syncope.application.catalog_sync.task_executor import SyncTaskExecutor

__all__ = [
    "FlatProofDeviceProtocol",
    "InvalidSyncPlanError",
    "LegacySyncSnapshotProviderProtocol",
    "ScopeSnapshotProvider",
    "StoredSyncPlan",
    "SyncDeleteExecutor",
    "SyncDeleteFailedError",
    "SyncDeletePreparationProtocol",
    "SyncDeleteStep",
    "SyncDeleteUncertainError",
    "SyncEvidenceError",
    "SyncExecutionError",
    "SyncExecutionResult",
    "SyncExecutor",
    "SyncPlanRepositoryProtocol",
    "SyncPlanner",
    "SyncPlanningError",
    "SyncRecoveryObservation",
    "SyncService",
    "SyncStep",
    "SyncStepRecord",
    "SyncStepState",
    "SyncTaskExecutor",
    "SyncTaskExecutorProtocol",
    "TransportSnapshotProvider",
    "compute_plan_fingerprint",
    "decode_plan",
    "encode_plan",
    "plan_scope",
    "plan_to_dict",
    "resolve_sync_scope",
    "snapshot_fingerprint",
    "unpromoted_delete_previews",
]
