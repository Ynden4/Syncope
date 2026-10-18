"""Device domain errors."""

from syncope.exceptions import DomainError


class EmptyDeviceIdError(DomainError):
    """Raised when a device id is empty."""


class EmptyDeviceRootError(DomainError):
    """Raised when a device root path is empty."""


class InvalidDeviceRootsError(DomainError):
    """Raised when the root layout is inconsistent (no roots, target not among roots, or target excluded)."""
