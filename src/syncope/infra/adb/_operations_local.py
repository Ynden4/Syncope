"""Windows-local backend adapter for Android file transfers."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Protocol

from syncope.domain.devices.scan import FilePrecondition
from syncope.infra.adb.errors import (
    AdbAccessError,
    AdbAlreadyExistsError,
    AdbConfigurationError,
    AdbDeviceError,
    AdbIOError,
    AdbNotFoundError,
    AdbOperationCancelledError,
    AdbPreconditionError,
    AdbUnsafePathError,
    AdbUnsupportedCapabilityError,
)
from syncope.infra.fs.errors import (
    DeviceAccessError,
    DeviceAlreadyExistsError,
    DeviceConfigurationError,
    DeviceNotFoundError,
    DeviceOperationCancelledError,
    DevicePreconditionError,
    DeviceUnsafePathError,
    UnsupportedPlatformError,
    WindowsDeviceError,
)
from syncope.infra.fs.windows.local import LocalSource, LocalTemp


class LocalFileBackend(Protocol):
    """Local side of a transfer; the default implementation is Windows-only."""

    def open_source(self, path: Path, expected: FilePrecondition) -> LocalSource:
        """Open a local regular source and verify its observed state."""

    def prepare_destination(self, path: Path) -> LocalTemp:
        """Create an owned temporary local destination."""


def _translate_local(error: BaseException) -> AdbDeviceError:
    """Translate a Windows-local failure into the Android error hierarchy."""
    if isinstance(error, DeviceAlreadyExistsError):
        return AdbAlreadyExistsError(str(error))
    if isinstance(error, DevicePreconditionError):
        return AdbPreconditionError(str(error))
    if isinstance(error, DeviceNotFoundError):
        return AdbNotFoundError(str(error))
    if isinstance(error, DeviceAccessError):
        return AdbAccessError(str(error))
    if isinstance(error, DeviceUnsafePathError):
        return AdbUnsafePathError(str(error))
    if isinstance(error, DeviceConfigurationError):
        return AdbConfigurationError(str(error))
    if isinstance(error, DeviceOperationCancelledError):
        return AdbOperationCancelledError(str(error))
    if isinstance(error, UnsupportedPlatformError):
        return AdbUnsupportedCapabilityError(str(error))
    if isinstance(error, WindowsDeviceError):
        return AdbIOError(str(error))
    return AdbIOError(str(error))


async def _open_local_source(
    backend: LocalFileBackend,
    local: Path,
    expected: FilePrecondition,
) -> LocalSource:
    """Open a local source off the event loop and clean it up on cancellation."""
    future = asyncio.get_running_loop().run_in_executor(None, backend.open_source, local, expected)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        source = await future
        with contextlib.suppress(BaseException):
            await source.close()
        raise


async def _prepare_local_destination(backend: LocalFileBackend, local: Path) -> LocalTemp:
    """Create a local temporary destination off the event loop."""
    future = asyncio.get_running_loop().run_in_executor(None, backend.prepare_destination, local)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        destination = await future
        with contextlib.suppress(BaseException):
            await destination.close()
        raise
