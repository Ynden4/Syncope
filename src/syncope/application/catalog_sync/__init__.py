"""Application services for dry and physical catalog synchronization."""

from __future__ import annotations

import importlib
from typing import Any

_BY_MODULE: dict[str, tuple[str, ...]] = {
    "codec": (
        "compute_plan_fingerprint",
        "decode_plan",
        "encode_plan",
        "unpromoted_delete_previews",
    ),
    "delete_executor": ("SyncDeleteExecutor",),
    "executor": (
        "SyncDeleteStep",
        "SyncExecutionResult",
        "SyncExecutor",
        "SyncStep",
        "SyncStepState",
    ),
    "planner": ("SyncPlanner", "snapshot_fingerprint"),
    "ports": (
        "FlatProofDeviceProtocol",
        "LegacySyncSnapshotProviderProtocol",
        "StoredSyncPlan",
        "SyncDeletePreparationProtocol",
        "SyncPlanRepositoryProtocol",
        "SyncRecoveryObservation",
        "SyncStepRecord",
        "SyncTaskExecutorProtocol",
    ),
    "scope": (
        "ScopeSnapshotProvider",
        "plan_scope",
        "plan_to_dict",
        "resolve_sync_scope",
    ),
    "service": ("SyncService", "TransportSnapshotProvider"),
    "task_executor": ("SyncTaskExecutor",),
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
    "FlatProofDeviceProtocol",
    "LegacySyncSnapshotProviderProtocol",
    "ScopeSnapshotProvider",
    "StoredSyncPlan",
    "SyncDeleteExecutor",
    "SyncDeletePreparationProtocol",
    "SyncDeleteStep",
    "SyncExecutionResult",
    "SyncExecutor",
    "SyncPlanRepositoryProtocol",
    "SyncPlanner",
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
