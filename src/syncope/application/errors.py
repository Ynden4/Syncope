"""Errors of the application layer (ADR-0026)."""

from syncope.exceptions import ApplicationError


class InvalidTaskDataError(ApplicationError):
    """Raised when a task DTO is inconsistent."""


class InvalidRequestError(ApplicationError):
    """Raised when a request is rejected before any task is created."""


class UnknownDeviceError(InvalidRequestError):
    """Raised when a device id is not present in the registry."""


class DeviceDisabledError(InvalidRequestError):
    """Raised when a scan is requested for a disabled device."""


class DeviceNotRunnableError(InvalidRequestError):
    """Raised when a device cannot be scanned on this platform or with this configuration."""


class DeviceBusyError(InvalidRequestError):
    """Raised when a scan of the same device is already running in this executor."""


class InvalidCursorError(InvalidRequestError):
    """Raised when a pagination cursor cannot be decoded."""


class UnknownTrackError(InvalidRequestError):
    """Raised when a catalog track id is not present."""


class CatalogConfigurationError(InvalidRequestError):
    """Raised when catalog paths or limits are unsafe or inconsistent."""


class TaskNotFoundError(InvalidRequestError):
    """Raised when a task id is not present in the journal."""


class InvalidTaskTransitionError(ApplicationError):
    """Raised when a task state change is not allowed by the state machine."""


class TaskVersionConflictError(ApplicationError):
    """Raised when a conditional journal update no longer matches the stored state/version."""


class TaskJournalError(ApplicationError):
    """Raised when the durable journal cannot be read or written."""


class ExecutorBusyError(ApplicationError):
    """Raised when another process already owns task execution for this database."""


class ExecutorStateError(ApplicationError):
    """Raised when an executor operation is used in the wrong lifecycle state."""


class SyncPlanNotFoundError(TaskNotFoundError):
    """Raised when a sealed sync plan id is not present in the ledger."""


class SyncPlanConsumedError(ApplicationError):
    """Raised when a plan already has a claimed apply task."""

    code = "sync_plan_consumed"


class SyncPlanStorageError(ApplicationError):
    """Raised when a stored plan artifact is corrupt or no longer usable."""


class SyncStepTransitionError(ApplicationError):
    """Raised when a conditional step transition no longer matches the ledger."""


class SyncEvidenceError(ApplicationError):
    """A targeted observation could not prove presence or absence."""


class SyncHashError(SyncEvidenceError):
    """A full-content digest could not be obtained within the dry budget."""


__all__ = [
    "ApplicationError",
    "CatalogConfigurationError",
    "DeviceBusyError",
    "DeviceDisabledError",
    "DeviceNotRunnableError",
    "ExecutorBusyError",
    "ExecutorStateError",
    "InvalidCursorError",
    "InvalidRequestError",
    "InvalidTaskDataError",
    "InvalidTaskTransitionError",
    "SyncEvidenceError",
    "SyncHashError",
    "SyncPlanConsumedError",
    "SyncPlanNotFoundError",
    "SyncPlanStorageError",
    "SyncStepTransitionError",
    "TaskJournalError",
    "TaskNotFoundError",
    "TaskVersionConflictError",
    "UnknownDeviceError",
    "UnknownTrackError",
]
