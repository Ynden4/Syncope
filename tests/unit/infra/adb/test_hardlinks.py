"""Android hard-link capability is opt-in and never exposed on Windows."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from factories.devices import make_android_device
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.infra.adb._operations import link
from syncope.infra.adb.errors import AdbConfigurationError
from syncope.infra.fs.windows_device import WindowsDevice


class _Gateway:
    pass


class _PathMap:
    async def ensure(self, gateway, *, require_all: bool = False):
        return {}


class _Probe:
    async def base(self):
        return None


def test_windows_adapter_does_not_expose_hard_links() -> None:
    assert not hasattr(WindowsDevice, "link")


def test_android_link_rejects_foreign_endpoints_before_any_io() -> None:
    device = make_android_device()
    source = DeviceLocation(DeviceId("other"), "/storage/emulated/0/Music/a.mp3")
    target = DeviceLocation(device.device_id, "/storage/emulated/0/Music/b.mp3")
    expected = FilePrecondition(size=1, modified_at=datetime(2026, 1, 1, tzinfo=UTC))

    with pytest.raises(AdbConfigurationError):
        asyncio.run(link(_Gateway(), device, _PathMap(), source, target, expected, _Probe()))


def test_android_link_rejects_the_same_endpoint() -> None:
    device = make_android_device()
    source = DeviceLocation(device.device_id, "/storage/emulated/0/Music/a.mp3")
    expected = FilePrecondition(size=1, modified_at=datetime(2026, 1, 1, tzinfo=UTC))

    with pytest.raises(AdbConfigurationError):
        asyncio.run(link(_Gateway(), device, _PathMap(), source, source, expected, _Probe()))
