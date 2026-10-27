"""Platform-independent contract checks for the Windows transport."""

from __future__ import annotations

import asyncio
import sys

import pytest

from factories.devices import make_android_device, make_windows_device
from factories.paths import make_location
from syncope.infra.fs.errors import (
    DeviceConfigurationError,
    UnsupportedDeviceKindError,
    UnsupportedPlatformError,
)
from syncope.infra.fs.windows_device import WindowsDevice


def test_adapter_rejects_non_windows_descriptor() -> None:
    with pytest.raises(UnsupportedDeviceKindError):
        WindowsDevice(make_android_device())


@pytest.mark.parametrize(("workers", "interval"), [(0, 0.1), (-1, 0.1), (1, 0.0), (1, -1.0)])
def test_adapter_rejects_invalid_configuration(workers: int, interval: float) -> None:
    with pytest.raises(DeviceConfigurationError):
        WindowsDevice(make_windows_device(), scan_workers=workers, progress_interval=interval)


def test_constructor_does_not_require_win32() -> None:
    adapter = WindowsDevice(make_windows_device())

    assert adapter.device_id == make_windows_device().device_id


@pytest.mark.skipif(sys.platform == "win32", reason="Win32 is available")
def test_operations_fail_explicitly_on_other_platforms() -> None:
    adapter = WindowsDevice(make_windows_device())

    with pytest.raises(UnsupportedPlatformError):
        asyncio.run(adapter.exists(make_location()))
    with pytest.raises(UnsupportedPlatformError):
        asyncio.run(adapter.full_scan())
