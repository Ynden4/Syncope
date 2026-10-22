"""Snapshot domain errors."""

from syncope.exceptions import DomainError


class InvalidDeviceSnapshotError(DomainError):
    """Raised when a device snapshot contains entries from another device."""


class SnapshotDeviceMismatchError(DomainError):
    """Raised when snapshots of different devices are compared."""


class SnapshotCoverageError(DomainError):
    """Snapshots are incomplete or have incompatible observation scopes."""
