"""Errors raised by the Android ADB transport.

Remote Android failures and local Windows-side failures are translated into
this hierarchy at the adapter boundary. Domain services never see ADB or
Win32 exception types.
"""

from syncope.exceptions import InfrastructureError


class AdbDeviceError(InfrastructureError):
    """Base error of the Android ADB transport."""


class AdbConfigurationError(AdbDeviceError):
    """The adapter or a direct operation was configured with invalid parameters."""


class AdbUnsupportedDeviceKindError(AdbConfigurationError):
    """The transport was given a descriptor of another device kind."""


class AdbBoundaryError(AdbDeviceError):
    """A path is outside managed roots, belongs to another device or targets a root."""


class AdbExcludedPathError(AdbBoundaryError):
    """A direct operation targets an excluded subtree."""


class AdbRootMappingChangedError(AdbDeviceError):
    """A configured root now resolves to a different physical path; reopen the adapter."""


class AdbUnsafePathError(AdbDeviceError):
    """A path traverses a symlink, link-like object or otherwise unsafe component."""


class AdbNotFoundError(AdbDeviceError):
    """The requested object does not exist."""


class AdbRootUnavailableError(AdbNotFoundError):
    """A configured device root is missing or unavailable."""


class AdbAccessError(AdbDeviceError):
    """The device denied access to a path."""


class AdbAlreadyExistsError(AdbDeviceError):
    """The destination exists and must not be overwritten."""


class AdbNotAFileError(AdbDeviceError):
    """The path exists but is not a regular file."""


class AdbNotADirectoryError(AdbDeviceError):
    """The path exists but is not a directory."""


class AdbPreconditionError(AdbDeviceError):
    """An observed file no longer matches the expected size or modification time."""


class AdbIOError(AdbDeviceError):
    """An unexpected file or shell I/O failure occurred."""


class AdbTransportError(AdbDeviceError):
    """The ADB server or device transport failed."""


class AdbTransportUnavailableError(AdbTransportError):
    """The ADB server is not reachable or the configured serial is absent."""


class AdbDeviceOfflineError(AdbTransportError):
    """The device exists but is offline."""


class AdbDeviceUnauthorizedError(AdbTransportError):
    """The device requires USB or wireless debugging authorization."""


class AdbTimeoutError(AdbTransportError):
    """An ADB operation exceeded its bounded time budget."""


class AdbProtocolError(AdbTransportError):
    """The ADB server returned a malformed or unexpected protocol frame."""


class AdbUnsupportedCapabilityError(AdbDeviceError):
    """The connected device or filesystem lacks a required operation."""


class AdbOperationCancelledError(AdbDeviceError):
    """An operation stopped cooperatively before completion."""


class AdbUncertainMutationError(AdbDeviceError):
    """A mutation may have completed even though the operation failed.

    The error keeps the operation, path and the last known stage so callers can
    run an explicit targeted observation instead of blindly retrying.
    """

    def __init__(
        self,
        message: str,
        *,
        operation: str,
        path: str,
        stage: str,
        side_effect_possible: bool = True,
    ) -> None:
        """Record the operation, path and stage that may have taken effect."""
        super().__init__(message)
        self.operation = operation
        self.path = path
        self.stage = stage
        self.side_effect_possible = side_effect_possible
