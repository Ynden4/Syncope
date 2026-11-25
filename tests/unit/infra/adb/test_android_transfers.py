"""Transfer tests for the Android transport with an in-memory local backend."""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import pytest

from factories.adb import FakeGateway, FakeNode
from factories.fake_local import FakeLocalBackend
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.infra.adb._operations import _create_staging_directory
from syncope.infra.adb.android_device import AndroidDevice
from syncope.infra.adb.errors import (
    AdbAlreadyExistsError,
    AdbConfigurationError,
    AdbIOError,
    AdbNotFoundError,
    AdbPreconditionError,
    AdbUncertainMutationError,
    AdbUnsupportedCapabilityError,
)

CONFIGURED = "/sdcard/Music"
PHYSICAL = "/storage/emulated/0/Music"


def make_device() -> Device:
    root = DeviceRoot(raw=CONFIGURED, slot="music")
    return Device(
        device_id=DeviceId("phone"),
        kind=DeviceKind.ANDROID,
        roots=(root,),
        target_root=root,
    )


def location(relative: str) -> DeviceLocation:
    return DeviceLocation(device_id=DeviceId("phone"), raw_path=f"{CONFIGURED}/{relative}")


def precondition(node: FakeNode) -> FilePrecondition:
    return FilePrecondition(size=node.stat.size, modified_at=node.stat.modified_at)


def make_gateway() -> FakeGateway:
    gateway = FakeGateway()
    gateway.add_root(CONFIGURED, PHYSICAL)
    return gateway


def set_mtime(path: Path, seconds: int, fraction_ns: int = 0) -> None:
    value = seconds * 1_000_000_000 + fraction_ns
    os.utime(path, ns=(value, value))


def make_precondition(path: Path) -> FilePrecondition:
    stat = path.stat()
    return FilePrecondition.from_timestamp_ns(stat.st_size, stat.st_mtime_ns)


def test_push_writes_no_overwrite_and_preserves_normalized_mtime(tmp_path: Path) -> None:
    gateway = make_gateway()
    local = FakeLocalBackend()
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway, local_backend=local)
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    set_mtime(source, 1_700_000_000, 750_000_000)
    expected = make_precondition(source)

    asyncio.run(adapter.push(source, location("Artist/target.bin"), expected=expected))

    node = gateway.node(PHYSICAL + "/Artist/target.bin")
    assert node is not None
    assert node.data == b"payload"
    assert node.mtime == 1_700_000_000
    assert not any(".syncope-" in path for path in gateway.nodes)
    assert local.sources[0].closed is True

    with pytest.raises(AdbAlreadyExistsError):
        asyncio.run(adapter.push(source, location("Artist/target.bin"), expected=expected))


def test_push_rejects_stale_source_and_reports_directory_target(tmp_path: Path) -> None:
    gateway = make_gateway()
    local = FakeLocalBackend()
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway, local_backend=local)
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    expected = make_precondition(source)
    set_mtime(source, 1_700_000_001)

    with pytest.raises(AdbPreconditionError):
        asyncio.run(adapter.push(source, location("a.bin"), expected=expected))

    gateway.mkdir(PHYSICAL + "/folder")
    with pytest.raises(AdbAlreadyExistsError):
        asyncio.run(adapter.push(source, location("folder"), expected=make_precondition(source)))


def test_push_rejects_source_changed_during_transfer(tmp_path: Path) -> None:
    gateway = make_gateway()
    local = FakeLocalBackend()
    local.changed_source = True
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway, local_backend=local)
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")

    with pytest.raises(AdbPreconditionError):
        asyncio.run(adapter.push(source, location("a.bin"), expected=make_precondition(source)))
    assert gateway.node(PHYSICAL + "/a.bin") is None


def test_pull_preserves_remote_mtime_and_never_overwrites(tmp_path: Path) -> None:
    gateway = make_gateway()
    gateway.put_file(PHYSICAL + "/a.bin", b"remote", mtime=1_600_000_000)
    local = FakeLocalBackend()
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway, local_backend=local)
    target = tmp_path / "copy.bin"
    expected = precondition(gateway.node(PHYSICAL + "/a.bin"))

    asyncio.run(adapter.pull(location("a.bin"), target, expected=expected))

    assert target.read_bytes() == b"remote"
    assert int(target.stat().st_mtime) == 1_600_000_000

    with pytest.raises(AdbAlreadyExistsError):
        asyncio.run(adapter.pull(location("a.bin"), target, expected=expected))


def test_pull_rejects_remote_change_during_transfer(tmp_path: Path) -> None:
    gateway = make_gateway()
    node = gateway.put_file(PHYSICAL + "/a.bin", b"abcdef", mtime=5)
    local = FakeLocalBackend()
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway, local_backend=local)
    target = tmp_path / "copy.bin"
    expected = precondition(node)

    def mutate() -> None:
        node.data = b"ABCDEF"
        node.mtime = 6

    gateway.recv_hook = mutate
    with pytest.raises(AdbPreconditionError):
        asyncio.run(adapter.pull(location("a.bin"), target, expected=expected))
    assert not target.exists()


def test_pull_translates_disk_full_and_mtime_failure(tmp_path: Path) -> None:
    gateway = make_gateway()
    node = gateway.put_file(PHYSICAL + "/a.bin", b"abcdef", mtime=5)
    local = FakeLocalBackend()
    local.fail_write = True
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway, local_backend=local)
    expected = precondition(node)

    with pytest.raises(AdbIOError):
        asyncio.run(adapter.pull(location("a.bin"), tmp_path / "disk.bin", expected=expected))
    assert not (tmp_path / "disk.bin").exists()

    local.fail_write = False
    local.fail_mtime = True
    with pytest.raises(AdbIOError):
        asyncio.run(adapter.pull(location("a.bin"), tmp_path / "mtime.bin", expected=expected))
    assert not (tmp_path / "mtime.bin").exists()


def test_remove_checks_precondition_and_is_idempotent_only_before_first_delete() -> None:
    gateway = make_gateway()
    node = gateway.put_file(PHYSICAL + "/a.bin", b"data", mtime=9)
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)
    expected = precondition(node)

    with pytest.raises(AdbPreconditionError):
        asyncio.run(
            adapter.remove(location("a.bin"), expected=FilePrecondition(size=1, modified_at=node.stat.modified_at))
        )
    assert gateway.node(PHYSICAL + "/a.bin") is not None

    asyncio.run(adapter.remove(location("a.bin"), expected=expected))
    assert gateway.node(PHYSICAL + "/a.bin") is None
    with pytest.raises(AdbNotFoundError):
        asyncio.run(adapter.remove(location("a.bin"), expected=expected))


def test_overlong_sync_path_is_rejected_before_remote_side_effects(tmp_path: Path) -> None:
    gateway = make_gateway()
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)
    source = tmp_path / "source.bin"
    source.write_bytes(b"x")
    long_path = "/".join(f"segment-{index:03d}-abcdefgh" for index in range(80)) + "/file.bin"

    with pytest.raises(AdbConfigurationError):
        asyncio.run(adapter.push(source, location(long_path), expected=make_precondition(source)))
    assert gateway.node(PHYSICAL + "/segment-000-abcdefgh") is None


def test_mtime_epoch_zero_is_not_absence() -> None:
    gateway = make_gateway()
    gateway.put_file(PHYSICAL + "/zero.bin", b"", mtime=0)
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)

    result = asyncio.run(adapter.take_snapshot_for([location("zero.bin")]))

    assert result.snapshot.complete is True
    assert result.snapshot.entries[0].modified_at == datetime(1970, 1, 1, tzinfo=UTC)


@pytest.mark.skipif(sys.platform != "win32", reason="default local backend is Windows-only")
def test_real_windows_local_backend_round_trip(tmp_path: Path) -> None:
    gateway = make_gateway()
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)
    source = tmp_path / "source.bin"
    source.write_bytes(b"windows-local")
    set_mtime(source, 1_650_000_000)

    asyncio.run(adapter.push(source, location("nested/target.bin"), expected=make_precondition(source)))
    assert gateway.node(PHYSICAL + "/nested/target.bin") is not None

    target = tmp_path / "copy.bin"
    remote = precondition(gateway.node(PHYSICAL + "/nested/target.bin"))
    asyncio.run(adapter.pull(location("nested/target.bin"), target, expected=remote))
    assert target.read_bytes() == b"windows-local"
    assert int(target.stat().st_mtime) == 1_650_000_000

    with pytest.raises(AdbAlreadyExistsError):
        asyncio.run(adapter.pull(location("nested/target.bin"), target, expected=remote))


def test_push_uses_verified_exclusive_fallback_when_hardlinks_are_unsupported(tmp_path: Path) -> None:
    gateway = make_gateway()
    gateway.hardlink_supported = False
    local = FakeLocalBackend()
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway, local_backend=local)
    source = tmp_path / "source.bin"
    source.write_bytes(b"fallback")
    set_mtime(source, 1_700_000_000)

    asyncio.run(adapter.push(source, location("fallback.bin"), expected=make_precondition(source)))

    node = gateway.node(PHYSICAL + "/fallback.bin")
    assert node is not None
    assert node.data == b"fallback"
    assert node.mtime == 1_700_000_000


def test_push_reports_uncertain_after_exclusive_partial_side_effect(tmp_path: Path) -> None:
    gateway = make_gateway()
    gateway.hardlink_supported = False
    gateway.publish_failure_code = 3
    local = FakeLocalBackend()
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway, local_backend=local)
    source = tmp_path / "source.bin"
    source.write_bytes(b"fallback")

    with pytest.raises(AdbUncertainMutationError) as caught:
        asyncio.run(adapter.push(source, location("fallback.bin"), expected=make_precondition(source)))
    assert caught.value.stage == "exclusive-publish"
    assert caught.value.side_effect_possible is True


def test_push_detects_replacement_after_open_and_keeps_foreign_file(tmp_path: Path) -> None:
    gateway = make_gateway()
    gateway.hardlink_supported = False

    def replace(target: str) -> None:
        gateway.put_file(target, b"foreign", mtime=123)

    gateway.publish_replace_hook = replace
    local = FakeLocalBackend()
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway, local_backend=local)
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")

    with pytest.raises(AdbUncertainMutationError) as caught:
        asyncio.run(adapter.push(source, location("fallback.bin"), expected=make_precondition(source)))

    assert caught.value.stage == "exclusive-publish"
    node = gateway.node(PHYSICAL + "/fallback.bin")
    assert node is not None
    assert node.data == b"foreign"
    assert node.mtime == 123


def test_push_reports_clean_failure_when_exclusive_create_was_denied(tmp_path: Path) -> None:
    gateway = make_gateway()
    gateway.hardlink_supported = False
    gateway.publish_failure_code = 6
    local = FakeLocalBackend()
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway, local_backend=local)
    source = tmp_path / "source.bin"
    source.write_bytes(b"fallback")

    with pytest.raises(AdbIOError):
        asyncio.run(adapter.push(source, location("fallback.bin"), expected=make_precondition(source)))
    assert gateway.node(PHYSICAL + "/fallback.bin") is None


def test_short_fallback_copy_is_uncertain_and_leaves_a_partial_target(tmp_path: Path) -> None:
    gateway = make_gateway()
    gateway.hardlink_supported = False
    gateway.publish_failure_code = 2
    local = FakeLocalBackend()
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway, local_backend=local)
    source = tmp_path / "source.bin"
    source.write_bytes(b"partial")

    with pytest.raises(AdbUncertainMutationError) as caught:
        asyncio.run(adapter.push(source, location("fallback.bin"), expected=make_precondition(source)))

    assert caught.value.stage == "exclusive-publish"
    assert gateway.node(PHYSICAL + "/fallback.bin") is not None


def test_partial_fallback_target_is_visible_to_a_targeted_snapshot(tmp_path: Path) -> None:
    gateway = make_gateway()
    gateway.hardlink_supported = False
    gateway.publish_failure_code = 3
    local = FakeLocalBackend()
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway, local_backend=local)
    source = tmp_path / "source.bin"
    source.write_bytes(b"partial")

    with pytest.raises(AdbUncertainMutationError):
        asyncio.run(adapter.push(source, location("fallback.bin"), expected=make_precondition(source)))

    observed = asyncio.run(adapter.take_snapshot_for([location("fallback.bin")]))
    assert observed.snapshot.complete is True
    assert [entry.location.raw_path for entry in observed.snapshot.entries] == [CONFIGURED + "/fallback.bin"]


def test_capability_probe_rejects_a_noop_descriptor_timestamp(tmp_path: Path) -> None:
    gateway = make_gateway()
    gateway.hardlink_supported = False
    gateway.touch_noop = True
    local = FakeLocalBackend()
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway, local_backend=local)
    source = tmp_path / "source.bin"
    source.write_bytes(b"fallback")

    with pytest.raises(AdbUnsupportedCapabilityError):
        asyncio.run(adapter.push(source, location("fallback.bin"), expected=make_precondition(source)))
    assert gateway.node(PHYSICAL + "/fallback.bin") is None


def test_capability_probe_blocks_fallback_before_creating_the_final_target(tmp_path: Path) -> None:
    gateway = make_gateway()
    gateway.hardlink_supported = False
    gateway.exclusive_failure_code = 4
    local = FakeLocalBackend()
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway, local_backend=local)
    source = tmp_path / "source.bin"
    source.write_bytes(b"fallback")

    with pytest.raises(AdbUnsupportedCapabilityError):
        asyncio.run(adapter.push(source, location("fallback.bin"), expected=make_precondition(source)))
    assert gateway.node(PHYSICAL + "/fallback.bin") is None


class CancelStagingGateway(FakeGateway):
    """Create the staging directory, then deliver cancellation."""

    def __init__(self) -> None:
        super().__init__()
        self.cancelled = False

    async def shell(self, command, *, timeout=None, expect_status=True):
        if command.startswith("mkdir ") and ".syncope-" in command and not self.cancelled:
            self.cancelled = True
            await super().shell(command, timeout=timeout, expect_status=expect_status)
            raise asyncio.CancelledError
        return await super().shell(command, timeout=timeout, expect_status=expect_status)


def test_cancelled_staging_creation_removes_its_own_directory() -> None:
    gateway = CancelStagingGateway()
    gateway.add_root(CONFIGURED, PHYSICAL)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_create_staging_directory(gateway, PurePosixPath(PHYSICAL)))

    assert not any(".syncope-" in path for path in gateway.nodes)


def test_hardlink_uses_exact_target_semantics() -> None:
    from syncope.infra.adb._shell import hardlink

    async def scenario() -> None:
        gateway = make_gateway()
        await hardlink(gateway, "/sdcard/a", "/sdcard/b")
        assert gateway.shell_calls
        assert "ln -T" in gateway.shell_calls[-1]

    asyncio.run(scenario())
