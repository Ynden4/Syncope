"""Device domain errors."""

from syncope.exceptions import DomainError


class EmptyDeviceIdError(DomainError):
    """Raised when a device id is empty."""


class EmptyDeviceRootError(DomainError):
    """Raised when a device root path is empty."""


class InvalidDeviceRootsError(DomainError):
    """Raised when the root layout is inconsistent (no roots, target not among roots, or target excluded)."""


class InvalidScanResultError(DomainError):
    """Raised when a scan result or issue is inconsistent."""


class InvalidScanProgressError(DomainError):
    """Raised when a scan progress event has invalid counters or phase completeness."""


class InvalidFilePreconditionError(DomainError):
    """Raised when an observed file state used as an operation precondition is invalid."""
