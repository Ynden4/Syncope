"""Path, root-alias and nested-root behavior for the Android transport."""

from __future__ import annotations

import asyncio
from pathlib import PurePosixPath

import pytest

from factories.adb import FakeGateway
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot
from syncope.domain.paths.errors import InvalidPathError
from syncope.domain.paths.models import CanonicalPath, DeviceLocation, RelativePath
from syncope.infra.adb._shell import parse_readlink_output, quote, stat_chain
from syncope.infra.adb.android_device import AndroidDevice
from syncope.infra.adb.errors import AdbAccessError, AdbProtocolError, AdbUnsafePathError


def test_readlink_output_removes_only_one_separator_and_keeps_spaces() -> None:
    assert parse_readlink_output(b"/storage/emulated/0/Music\n") == "/storage/emulated/0/Music"
    assert parse_readlink_output(b"/storage/emulated/0/Music \n") == "/storage/emulated/0/Music "
    assert parse_readlink_output(b"/storage/emulated/0/Music") == "/storage/emulated/0/Music"
    with pytest.raises(AdbProtocolError):
        parse_readlink_output(b"")


def test_readlink_output_rejects_malformed_responses() -> None:
    with pytest.raises(AdbProtocolError):
        parse_readlink_output(b"relative/path\n")
    with pytest.raises(AdbProtocolError):
        parse_readlink_output(b"/one\n/two\n")
    with pytest.raises(AdbProtocolError):
        parse_readlink_output(b"/bad\x00path\n")


def test_stat_chain_keeps_missing_prefixes_as_absence() -> None:
    gateway = FakeGateway()
    gateway.add_root("/sdcard/Music", "/storage/emulated/0/Music")

    entries = asyncio.run(
        stat_chain(
            gateway,
            ["/storage/emulated/0/Music", "/storage/emulated/0/Music/Missing"],
        )
    )

    assert entries[0].stat is not None
    assert entries[1].stat is None


def test_stat_chain_propagates_access_error_for_a_prefix() -> None:
    gateway = FakeGateway()
    gateway.add_root("/sdcard/Music", "/storage/emulated/0/Music")
    gateway.stat_errors["/storage/emulated/0/Music/Denied"] = AdbAccessError("denied")

    with pytest.raises(AdbAccessError):
        asyncio.run(
            stat_chain(
                gateway,
                ["/storage/emulated/0/Music", "/storage/emulated/0/Music/Denied"],
            )
        )


def make_device(roots: tuple[DeviceRoot, ...]) -> Device:
    return Device(
        device_id=DeviceId("phone"),
        kind=DeviceKind.ANDROID,
        roots=roots,
        target_root=roots[0],
    )


def test_shell_quoting_handles_spaces_unicode_and_shell_metacharacters() -> None:
    import shlex

    values = [
        "plain",
        "/sdcard/Music/Artist/song name.mp3",
        "/sdcard/Music/Музыка/песня.mp3",
        "/sdcard/Music/-leading; $dollar `tick` 'quote'.mp3",
    ]
    for value in values:
        assert shlex.split(quote(value)) == [value]


def test_scan_preserves_special_names_and_configured_paths() -> None:
    gateway = FakeGateway()
    configured = "/sdcard/Music"
    physical = "/storage/emulated/0/Music"
    gateway.add_root(configured, physical)
    names = ["-leading; $dollar.mp3", "space name.mp3", "Музыка.mp3"]
    for name in names:
        gateway.put_file(physical + "/" + name, b"x")
    device = make_device((DeviceRoot(configured, "music"),))
    adapter = AndroidDevice(device, serial="SERIAL", gateway=gateway)

    result = asyncio.run(adapter.full_scan())

    assert result.complete is False
    assert {entry.raw_path for entry in result.entries} == {configured + "/" + name for name in names}
    special = DeviceLocation(DeviceId("phone"), configured + "/" + names[0])
    assert asyncio.run(adapter.exists(special)) is True
    assert asyncio.run(adapter.read_slice(special, 0, 1)) == b"x"


def test_nested_root_is_rescanned_when_parent_branch_is_incomplete() -> None:
    gateway = FakeGateway()
    configured = "/sdcard/Music"
    physical = "/storage/emulated/0/Music"
    gateway.add_root(configured, physical)
    gateway.mkdir(physical + "/Sub")
    gateway.put_file(physical + "/Sub/nested.mp3", b"x")
    gateway.fail_listing.add(physical)
    device = make_device(
        (
            DeviceRoot(configured, "music"),
            DeviceRoot(configured + "/Sub", "music"),
        )
    )
    adapter = AndroidDevice(device, serial="SERIAL", gateway=gateway)

    result = asyncio.run(adapter.full_scan())

    assert result.complete is False
    assert [entry.raw_path for entry in result.entries] == [configured + "/Sub/nested.mp3"]


def test_physically_equal_roots_in_different_slots_keep_both_logical_results() -> None:
    gateway = FakeGateway()
    first = "/sdcard/Music"
    second = "/storage/emulated/0/Music"
    gateway.add_root(first, second)
    gateway.put_file(second + "/a.mp3", b"a")
    device = make_device(
        (
            DeviceRoot(first, "first"),
            DeviceRoot(second, "second"),
        )
    )
    adapter = AndroidDevice(device, serial="SERIAL", gateway=gateway)

    result = asyncio.run(adapter.full_scan())

    assert result.complete is False
    assert [entry.raw_path for entry in result.entries] == [first + "/a.mp3", second + "/a.mp3"]


def test_nested_root_with_a_different_physical_mapping_is_scanned() -> None:
    gateway = FakeGateway()
    outer = "/sdcard/Music"
    inner = "/sdcard/Music/Sub"
    gateway.add_root(outer, "/storage/outer/Music")
    gateway.add_root(inner, "/storage/inner/Sub")
    gateway.put_file("/storage/outer/Music/outer.mp3", b"o")
    gateway.put_file("/storage/inner/Sub/inner.mp3", b"i")
    device = make_device(
        (
            DeviceRoot(outer, "music"),
            DeviceRoot(inner, "music"),
        )
    )
    adapter = AndroidDevice(device, serial="SERIAL", gateway=gateway)

    result = asyncio.run(adapter.full_scan())

    assert result.complete is False
    assert {entry.raw_path for entry in result.entries} == {outer + "/outer.mp3", inner + "/inner.mp3"}


def test_intermediate_symlink_is_rejected_for_direct_operations() -> None:
    gateway = FakeGateway()
    configured = "/sdcard/Music"
    physical = "/storage/emulated/0/Music"
    gateway.add_root(configured, physical)
    gateway.put_symlink(physical + "/link")
    device = make_device((DeviceRoot(configured, "music"),))
    adapter = AndroidDevice(device, serial="SERIAL", gateway=gateway)

    with pytest.raises(AdbUnsafePathError):
        asyncio.run(adapter.exists(DeviceLocation(DeviceId("phone"), configured + "/link/secret.mp3")))


def test_canonical_paths_reject_traversal_before_io() -> None:
    gateway = FakeGateway()
    gateway.add_root("/sdcard/Music", "/storage/emulated/0/Music")
    with pytest.raises(InvalidPathError):
        CanonicalPath(slot="music", path=RelativePath(PurePosixPath("../escape")))

    with pytest.raises(InvalidPathError):
        DeviceLocation(DeviceId("phone"), "/sdcard/Music/../escape.mp3")
