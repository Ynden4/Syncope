"""Public facade for device snapshots and comparison (ADR-0010, ADR-0020).

Domain errors are intentionally not re-exported; import them from
`syncope.domain.snapshots.errors`.
"""

from syncope.domain.snapshots.compare import compare_snapshots
from syncope.domain.snapshots.models import (
    DeviceSnapshot,
    SnapshotDiff,
    SnapshotResult,
    SnapshotScopeKind,
    TrackSnapshot,
)

__all__ = [
    "DeviceSnapshot",
    "SnapshotDiff",
    "SnapshotResult",
    "SnapshotScopeKind",
    "TrackSnapshot",
    "compare_snapshots",
]
