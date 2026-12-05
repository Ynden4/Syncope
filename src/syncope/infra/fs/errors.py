"""Errors raised by filesystem device adapters."""

from syncope.exceptions import InfrastructureError, SyncopeBaseError


class WindowsDeviceError(InfrastructureError):
    """Base error of the Windows filesystem transport."""


class UnsupportedDeviceKindError(WindowsDeviceError):
    """The transport was given a descriptor of another device kind."""


class UnsupportedPlatformError(WindowsDeviceError):
    """The Win32 filesystem API is not available on this platform."""


class DeviceConfigurationError(WindowsDeviceError):
    """The adapter was configured with an invalid parameter."""


class DeviceBoundaryError(WindowsDeviceError):
    """A path is outside the managed roots, belongs to another device or targets a root."""


class DeviceExcludedPathError(DeviceBoundaryError):
    """A direct operation targets an excluded subtree."""


class DeviceUnsafePathError(WindowsDeviceError):
    """A path traverses a reparse point, symlink or junction."""


class DeviceNotFoundError(WindowsDeviceError):
    """The requested object does not exist."""


class DeviceRootUnavailableError(DeviceNotFoundError):
    """A configured device root itself is missing or unavailable."""


class DeviceAlreadyExistsError(WindowsDeviceError):
    """The destination exists and must not be overwritten."""


class DeviceNotAFileError(WindowsDeviceError):
    """The path exists but is not a regular file."""


class DeviceNotADirectoryError(WindowsDeviceError):
    """The path exists but is not a directory."""


class DeviceAccessError(WindowsDeviceError):
    """The operating system denied access to a path."""


class DeviceIOError(WindowsDeviceError):
    """An unexpected filesystem I/O error occurred."""


class DevicePreconditionError(WindowsDeviceError):
    """An observed file no longer matches the expected size or modification time."""


class DeviceOperationCancelledError(WindowsDeviceError):
    """A blocking operation stopped cooperatively before completion."""


class _StopWalkError(SyncopeBaseError):
    """Internal cooperative stop signal for a worker."""
