"""Explicit deletion application slice (ADR-0032)."""

from syncope.application.deletion.codec import (
    DeletionArtifactError,
    decode_deletion,
    encode_deletion,
)
from syncope.application.deletion.guards import DeletionGuards
from syncope.application.deletion.m3u8 import purge_m3u8
from syncope.application.deletion.models import (
    DeletionArtifact,
    DeletionResult,
    DeletionStepState,
    DeletionStepView,
    DeletionTarget,
    PlaylistGuard,
)

__all__ = [
    "DeletionArtifact",
    "DeletionArtifactError",
    "DeletionGuards",
    "DeletionResult",
    "DeletionStepState",
    "DeletionStepView",
    "DeletionTarget",
    "PlaylistGuard",
    "decode_deletion",
    "encode_deletion",
    "purge_m3u8",
]


def __getattr__(name: str) -> object:
    if name == "DeletionPlanner":
        from syncope.application.deletion.planner import DeletionPlanner

        return DeletionPlanner
    if name == "DeletionService":
        from syncope.application.deletion.service import DeletionService

        return DeletionService
    raise AttributeError(name)
