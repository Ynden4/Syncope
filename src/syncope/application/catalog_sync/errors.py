"""Errors of the catalog synchronization slice."""

from __future__ import annotations

from syncope.domain.devices.models import DeviceId
from syncope.exceptions import ApplicationError


class SyncError(ApplicationError):
    """Root error of catalog synchronization."""


class SyncArtifactError(SyncError):
    """A plan payload is malformed, non-canonical or tampered with."""


InvalidSyncPlanError = SyncArtifactError


class SyncPlanningError(SyncError, ValueError):
    """Raised when a dry plan cannot be built safely."""


class InvalidCoverageError(SyncError):
    """A snapshot entry lies outside the frozen scope roots."""

    def __init__(self, device_id: DeviceId) -> None:
        super().__init__(f"snapshot entry lies outside device roots: {device_id.value}")
        self.device_id = device_id


class SyncExecutionError(SyncError, RuntimeError):
    """A physical action could not be completed safely."""


class SyncDeleteFailedError(SyncError):
    """The delete was rejected before dispatch."""


class SyncDeleteUncertainError(SyncError):
    """The transport may have performed the delete, but the result is unknown."""


__all__ = [
    "InvalidCoverageError",
    "InvalidSyncPlanError",
    "SyncArtifactError",
    "SyncDeleteFailedError",
    "SyncDeleteUncertainError",
    "SyncError",
    "SyncExecutionError",
    "SyncPlanningError",
]
