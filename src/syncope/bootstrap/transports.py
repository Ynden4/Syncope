"""Lazy transport construction in the composition root (ADR-0026).

Adapters are created only for an allowed scan, from the frozen configuration;
registry browsing never imports or starts ADB and never walks a disk.
"""

from __future__ import annotations

import sys

from syncope.application.devices.ports import DeviceTransportProviderProtocol, TransportLeaseProtocol
from syncope.application.dto.devices import DeviceEntry
from syncope.application.errors import DeviceNotRunnableError
from syncope.domain.devices.models import DeviceKind
from syncope.domain.devices.ports import BaseDevice


class _TransportLease(TransportLeaseProtocol):
    def __init__(self, device: BaseDevice) -> None:
        self._device = device
        self._closed = False

    @property
    def device(self) -> BaseDevice:
        return self._device

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        close = getattr(self._device, "close", None)
        if close is not None:
            await close()


class ConfigTransportProvider(DeviceTransportProviderProtocol):
    """Creates `WindowsDevice`/`AndroidDevice` from frozen registry entries."""

    def __init__(self, platform: str = sys.platform) -> None:
        self._platform = platform

    def unavailable_reason(self, entry: DeviceEntry) -> str | None:
        """Platform/configuration limits, without any transport I/O."""
        if entry.kind is DeviceKind.WINDOWS and self._platform != "win32":
            return "windows devices can be scanned only on Windows"
        if entry.kind is DeviceKind.ANDROID and not entry.serial:
            return "no ADB serial is configured"
        return None

    async def acquire(self, entry: DeviceEntry) -> TransportLeaseProtocol:
        """Instantiate the adapter lazily; the constructor performs no network I/O."""
        reason = self.unavailable_reason(entry)
        if reason is not None:
            raise DeviceNotRunnableError(reason)
        device = entry.device
        if device is None:
            raise DeviceNotRunnableError(f"device {entry.device_id.value!r} has no usable descriptor")
        options = entry.options
        if entry.kind is DeviceKind.WINDOWS:
            from syncope.infra.fs.windows_device import WindowsDevice

            return _TransportLease(
                WindowsDevice(device, scan_workers=options.workers, progress_interval=options.progress_interval)
            )
        from syncope.infra.adb.android_device import AndroidDevice

        adb = options.adb
        if adb is None or entry.serial is None:
            raise DeviceNotRunnableError(f"device {entry.device_id.value!r} has no ADB options")
        return _TransportLease(
            AndroidDevice(
                device,
                serial=entry.serial,
                host=adb.host,
                port=adb.port,
                connect_timeout=adb.connect_timeout,
                read_timeout=adb.read_timeout,
                write_timeout=adb.write_timeout,
                scan_workers=options.workers,
                progress_interval=options.progress_interval,
                max_connections=adb.max_connections,
            )
        )
