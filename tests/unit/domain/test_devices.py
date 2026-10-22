"""Unit tests for storage node models and the transport port (ADR-0008)."""

import dataclasses
from collections.abc import Iterable, Sequence
from pathlib import Path, PurePosixPath

import pytest

from factories.devices import ANDROID_ROOT, WINDOWS_ROOT, make_android_device, make_root, make_windows_device
from factories.paths import make_location
from factories.snapshots import make_snapshot
from syncope.domain.devices.errors import EmptyDeviceIdError, EmptyDeviceRootError, InvalidDeviceRootsError
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.paths.models import DeviceLocation, RelativePath
from syncope.domain.snapshots.models import DeviceSnapshot


class TestDeviceId:
    """`DeviceId` must not be empty."""

    def test_value_is_kept(self) -> None:
        assert DeviceId(value="pc").value == "pc"

    def test_empty_id_is_rejected(self) -> None:
        with pytest.raises(EmptyDeviceIdError):
            DeviceId(value="")

    def test_ids_compare_by_value(self) -> None:
        assert DeviceId(value="pc") == DeviceId(value="pc")
        assert DeviceId(value="pc") != DeviceId(value="phone")

    def test_is_hashable(self) -> None:
        assert {DeviceId(value="pc"), DeviceId(value="pc")} == {DeviceId(value="pc")}


class TestDeviceRoot:
    """A root folder always belongs to a non-empty library slot."""

    def test_valid_root(self) -> None:
        root = DeviceRoot(raw=WINDOWS_ROOT, slot="music")

        assert root.raw == WINDOWS_ROOT
        assert root.slot == "music"

    def test_empty_raw_path_is_rejected(self) -> None:
        with pytest.raises(EmptyDeviceRootError):
            DeviceRoot(raw="", slot="music")

    def test_empty_slot_is_rejected(self) -> None:
        with pytest.raises(EmptyDeviceRootError):
            DeviceRoot(raw=WINDOWS_ROOT, slot="")

    def test_is_frozen(self) -> None:
        root = make_root()

        with pytest.raises(dataclasses.FrozenInstanceError):
            root.slot = "other"


class TestDeviceKind:
    """Two node kinds are supported: Windows and Android."""

    @pytest.mark.parametrize(("kind", "expected"), [(DeviceKind.WINDOWS, "windows"), (DeviceKind.ANDROID, "android")])
    def test_kind_values(self, kind: DeviceKind, expected: str) -> None:
        assert kind.value == expected


class TestDevice:
    """`Device` validates the consistency of its folder layout."""

    def test_device_with_single_root(self) -> None:
        device = make_windows_device()

        assert device.device_id == DeviceId(value="pc")
        assert device.kind is DeviceKind.WINDOWS
        assert device.roots == (make_root(WINDOWS_ROOT, "music"),)
        assert device.target_root == device.roots[0]
        assert device.excluded == ()
        assert device.name is None

    def test_device_without_roots_is_rejected(self) -> None:
        with pytest.raises(InvalidDeviceRootsError):
            Device(
                device_id=DeviceId(value="pc"),
                kind=DeviceKind.WINDOWS,
                roots=(),
                target_root=make_root(),
            )

    def test_target_root_outside_roots_is_rejected(self) -> None:
        with pytest.raises(InvalidDeviceRootsError):
            make_windows_device(target_root=make_root(r"D:\Other"))

    def test_excluded_target_root_is_rejected(self) -> None:
        target = make_root()

        with pytest.raises(InvalidDeviceRootsError):
            Device(
                device_id=DeviceId(value="pc"),
                kind=DeviceKind.WINDOWS,
                roots=(target,),
                target_root=target,
                excluded=(target,),
            )

    def test_excluded_non_target_root_is_allowed(self) -> None:
        target = make_root(WINDOWS_ROOT, "music")
        excluded = make_root(r"C:\Music\Temp", "music")

        device = make_windows_device(roots=(target, excluded), target_root=target, excluded=(excluded,))

        assert device.excluded == (excluded,)

    def test_android_device(self) -> None:
        device = make_android_device(name="Pixel")

        assert device.kind is DeviceKind.ANDROID
        assert device.roots[0].raw == ANDROID_ROOT
        assert device.name == "Pixel"

    def test_device_is_frozen(self) -> None:
        device = make_windows_device()

        with pytest.raises(dataclasses.FrozenInstanceError):
            device.name = "renamed"


class _CompleteTransport(BaseDevice):
    """Minimal concrete transport used to check the port contract."""

    def __init__(self, device_id: DeviceId) -> None:
        self._device_id = device_id

    @property
    def device_id(self) -> DeviceId:
        return self._device_id

    async def scan(self, path: RelativePath) -> Sequence[DeviceLocation]:
        return ()

    async def full_scan(self) -> Sequence[DeviceLocation]:
        return ()

    async def exists(self, location: DeviceLocation) -> bool:
        return False

    async def push(self, local: Path, location: DeviceLocation) -> None:
        return None

    async def pull(self, location: DeviceLocation, local: Path) -> None:
        return None

    async def remove(self, location: DeviceLocation) -> None:
        return None

    async def read_slice(self, location: DeviceLocation, offset: int, size: int) -> bytes:
        return b""

    async def take_snapshot(self) -> DeviceSnapshot:
        return make_snapshot(device_id=self._device_id.value)

    async def take_snapshot_for(self, locations: Iterable[DeviceLocation]) -> DeviceSnapshot:
        return make_snapshot(device_id=self._device_id.value)


class _IncompleteTransport(BaseDevice):
    """Transport that implements only the identity and forgets the operations."""

    @property
    def device_id(self) -> DeviceId:
        return DeviceId(value="pc")


class TestBaseDevicePort:
    """The transport port is an abstract contract implemented by infra classes."""

    def test_port_cannot_be_instantiated(self) -> None:
        with pytest.raises(TypeError):
            BaseDevice()  # type: ignore[abstract]

    def test_incomplete_implementation_cannot_be_instantiated(self) -> None:
        with pytest.raises(TypeError):
            _IncompleteTransport()  # type: ignore[abstract]

    def test_complete_implementation_is_a_transport(self) -> None:
        transport = _CompleteTransport(DeviceId(value="pc"))

        assert isinstance(transport, BaseDevice)
        assert transport.device_id == DeviceId(value="pc")

    async def test_complete_implementation_serves_the_async_contract(self) -> None:
        transport = _CompleteTransport(DeviceId(value="pc"))
        location = make_location("pc")

        assert await transport.scan(RelativePath(value=PurePosixPath("Artist"))) == ()
        assert await transport.exists(location) is False
        assert await transport.read_slice(location, 0, 1) == b""
        assert (await transport.take_snapshot()).device_id == transport.device_id
        assert (await transport.take_snapshot_for([location])).device_id == transport.device_id
