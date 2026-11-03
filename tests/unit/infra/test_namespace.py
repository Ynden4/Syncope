"""Reserved service namespace and adapter coordination tests."""

from __future__ import annotations

import asyncio
from pathlib import PurePosixPath

import pytest

from factories.adb import FakeGateway
from factories.fake_local import FakeLocalBackend
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.infra._namespace import contains_reserved_component, is_reserved_service_name
from syncope.infra.adb.android_device import AndroidDevice
from syncope.infra.adb.errors import AdbBoundaryError

CONFIGURED = "/sdcard/Music"
PHYSICAL = "/storage/emulated/0/Music"
UPLOAD = ".syncope-" + "a" * 32
PROBE = ".syncope-probe-" + "b" * 32
TEMP = ".syncope-" + "c" * 32 + ".tmp"


def make_device(roots: tuple[DeviceRoot, ...] | None = None) -> Device:
    resolved = roots or (DeviceRoot(CONFIGURED, "music"),)
    return Device(DeviceId("phone"), DeviceKind.ANDROID, resolved, resolved[0])


def make_adapter(gateway: FakeGateway, device: Device | None = None) -> AndroidDevice:
    return AndroidDevice(device or make_device(), serial="SERIAL", gateway=gateway)


def location(relative: str) -> DeviceLocation:
    return DeviceLocation(DeviceId("phone"), f"{CONFIGURED}/{relative}")


def test_exact_service_patterns_are_reserved() -> None:
    assert is_reserved_service_name(UPLOAD)
    assert is_reserved_service_name(PROBE)
    assert is_reserved_service_name(TEMP)
    assert not is_reserved_service_name(".syncope-unrelated")
    assert not is_reserved_service_name(".syncope-" + "a" * 31)
    assert not is_reserved_service_name(".syncope-" + "g" * 32)


def test_contains_reserved_component_checks_every_part() -> None:
    assert contains_reserved_component(PurePosixPath("/Music") / UPLOAD / "payload")
    assert not contains_reserved_component(PurePosixPath("/Music/.syncope-unrelated"))


def test_scan_skips_exact_service_objects_and_keeps_unrelated_dotfiles() -> None:
    gateway = FakeGateway()
    gateway.add_root(CONFIGURED, PHYSICAL)
    gateway.mkdir(PHYSICAL + "/" + UPLOAD)
    gateway.mkdir(PHYSICAL + "/" + PROBE)
    gateway.put_file(PHYSICAL + "/" + TEMP, b"t")
    gateway.put_file(PHYSICAL + "/.syncope-unrelated", b"u")
    adapter = make_adapter(gateway)

    result = asyncio.run(adapter.full_scan())

    assert [entry.raw_path for entry in result.entries] == [CONFIGURED + "/.syncope-unrelated"]


def test_direct_operation_in_reserved_namespace_is_rejected() -> None:
    gateway = FakeGateway()
    gateway.add_root(CONFIGURED, PHYSICAL)
    adapter = make_adapter(gateway)

    with pytest.raises(AdbBoundaryError):
        asyncio.run(adapter.exists(location(UPLOAD + "/payload")))
    with pytest.raises(AdbBoundaryError):
        asyncio.run(adapter.exists(location(TEMP)))


def test_managed_root_in_reserved_namespace_is_rejected() -> None:
    gateway = FakeGateway()
    device = make_device((DeviceRoot("/sdcard/" + UPLOAD, "music"),))
    adapter = make_adapter(gateway, device)

    with pytest.raises(AdbBoundaryError):
        asyncio.run(adapter.full_scan())


class BlockingGateway(FakeGateway):
    """Fake gateway that pauses directory listing until released."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def listdir(self, path: str):
        self.started.set()
        await self.release.wait()
        return await super().listdir(path)


class BlockingSendGateway(FakeGateway):
    """Fake gateway that pauses the first remote write (the probe payload)."""

    def __init__(self) -> None:
        super().__init__()
        self.send_started = asyncio.Event()
        self.send_release = asyncio.Event()

    async def send(self, path, chunks, *, mode: int, mtime: int) -> None:
        if not self.send_started.is_set():
            self.send_started.set()
            await self.send_release.wait()
        await super().send(path, chunks, mode=mode, mtime=mtime)


def test_probe_waits_for_observation_and_scan_waits_for_probe(tmp_path) -> None:
    gateway = BlockingSendGateway()
    gateway.add_root(CONFIGURED, PHYSICAL)
    gateway.put_file(PHYSICAL + "/a.mp3", b"a")
    adapter = AndroidDevice(
        make_device(),
        serial="SERIAL",
        gateway=gateway,
        local_backend=FakeLocalBackend(),
    )
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    stat = source.stat()
    expected = FilePrecondition.from_timestamp_ns(stat.st_size, stat.st_mtime_ns)

    async def scenario() -> None:
        push = asyncio.create_task(adapter.push(source, location("new.mp3"), expected=expected))
        await gateway.send_started.wait()
        scan = asyncio.create_task(adapter.full_scan())
        await asyncio.sleep(0)
        assert not scan.done()
        gateway.send_release.set()
        await push
        await scan
        assert gateway.node(PHYSICAL + "/new.mp3") is not None

    asyncio.run(scenario())


def test_scan_and_mutation_share_one_coordination_lock() -> None:
    gateway = BlockingGateway()
    gateway.add_root(CONFIGURED, PHYSICAL)
    gateway.put_file(PHYSICAL + "/a.mp3", b"a")
    adapter = make_adapter(gateway)

    async def scenario() -> None:
        scan = asyncio.create_task(adapter.full_scan())
        await gateway.started.wait()
        waiter = asyncio.create_task(adapter.exists(location("a.mp3")))
        await asyncio.sleep(0)
        assert not waiter.done()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        gateway.release.set()
        await scan
        assert await adapter.exists(location("a.mp3")) is True

    asyncio.run(scenario())
