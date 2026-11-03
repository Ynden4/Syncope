"""Public facade for Omni-Delete planning models and the deleter port (ADR-0011).

Domain errors are intentionally not re-exported; import them from
`syncope.domain.deletion.errors`.
"""

from syncope.domain.deletion.models import (
    DeletionPlan,
    DeletionStep,
    DeletionStepRecord,
    DeletionStepStatus,
    DeletionTarget,
)
from syncope.domain.deletion.protocols import TrackDeleterProtocol

__all__ = [
    "DeletionPlan",
    "DeletionStep",
    "DeletionStepRecord",
    "DeletionStepStatus",
    "DeletionTarget",
    "TrackDeleterProtocol",
]
