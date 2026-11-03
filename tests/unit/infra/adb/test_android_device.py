"""Contract and behavior tests for the Android device transport."""

from __future__ import annotations

import asyncio
import itertools
from datetime import UTC, datetime
from pathlib import PurePosixPath

import pytest

from factories.adb import FakeGateway, FakeNode
from factories.devices import make_android_device, make_windows_device
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot
from syncope.domain.devices.scan import FilePrecondition, ScanPhase, ScanProgress
from syncope.domain.paths.models import DeviceLocation
from syncope.infra.adb.android_device import AndroidDevice
from syncope.infra.adb.errors import (
    AdbBoundaryError,
    AdbConfigurationError,
    AdbExcludedPathError,
    AdbNotAFileError,
    AdbNotFoundError,
    AdbRootMappingChangedError,
    AdbUnsafePathError,
    AdbUnsupportedCapabilityError,
    AdbUnsupportedDeviceKindError,
)

CONFIGURED = "/sdcard/Music"
PHYSICAL = "/storage/emulated/0/Music"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def make_device(
    *,
    roots: tuple[DeviceRoot, ...] | None = None,
    excluded: tuple[DeviceRoot, ...] = (),
) -> Device:
    resolved = (DeviceRoot(raw=CONFIGURED, slot="music"),) if roots is None else roots
    return Device(
        device_id=DeviceId("phone"),
        kind=DeviceKind.ANDROID,
        roots=resolved,
        target_root=resolved[0],
        excluded=excluded,
    )


def location_for(relative: str) -> DeviceLocation:
    return DeviceLocation(device_id=DeviceId("phone"), raw_path=f"{CONFIGURED}/{relative}")


def make_location(path: str) -> DeviceLocation:
    return DeviceLocation(device_id=DeviceId("phone"), raw_path=path)


def make_precondition(node: FakeNode) -> FilePrecondition:
    return FilePrecondition(size=node.stat.size, modified_at=node.stat.modified_at)


def make_gateway() -> tuple[FakeGateway, AndroidDevice]:
    gateway = FakeGateway()
    gateway.add_root(CONFIGURED, PHYSICAL)
    return gateway, AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)


def test_constructor_rejects_wrong_kind_and_invalid_config() -> None:
    with pytest.raises(AdbUnsupportedDeviceKindError):
        AndroidDevice(make_windows_device(), serial="SERIAL")
    with pytest.raises(AdbConfigurationError):
        AndroidDevice(make_android_device(), serial="")
    with pytest.raises(AdbConfigurationError):
        AndroidDevice(make_android_device(), serial="SERIAL", port=0)
    with pytest.raises(AdbConfigurationError):
        AndroidDevice(make_android_device(), serial="SERIAL", scan_workers=0)
    with pytest.raises(AdbConfigurationError):
        AndroidDevice(make_android_device(), serial="SERIAL", read_timeout=float("inf"))


def test_constructor_does_not_call_the_gateway() -> None:
    gateway = FakeGateway()
    gateway.fail_transport = True
    adapter = AndroidDevice(make_android_device(), serial="SERIAL", gateway=gateway)
    assert adapter.device_id == make_android_device().device_id


def test_scan_uses_configured_namespace_mirrors_and_exclusions() -> None:
    gateway = FakeGateway()
    gateway.add_root(CONFIGURED, PHYSICAL)
    gateway.add_root("/storage/emulated/0/Download", "/storage/emulated/0/Download")
    device = make_device(
        roots=(
            DeviceRoot(raw=CONFIGURED, slot="music"),
            DeviceRoot(raw="/storage/emulated/0/Download", slot="music"),
        ),
        excluded=(DeviceRoot(raw=CONFIGURED + "/Temp", slot="music"),),
    )
    gateway.mkdir(PHYSICAL + "/Artist")
    gateway.put_file(PHYSICAL + "/Artist/a.mp3", b"a", mtime=10)
    gateway.mkdir(PHYSICAL + "/Temp")
    gateway.put_file(PHYSICAL + "/Temp/hidden.mp3", b"x")
    gateway.mkdir("/storage/emulated/0/Download/Artist")
    gateway.put_file("/storage/emulated/0/Download/Artist/b.mp3", b"b", mtime=20)
    adapter = AndroidDevice(device, serial="SERIAL", gateway=gateway)

    result = asyncio.run(adapter.scan(make_canonical()))

    assert result.complete is False
    assert [entry.raw_path for entry in result.entries] == [
        CONFIGURED + "/Artist/a.mp3",
        "/storage/emulated/0/Download/Artist/b.mp3",
    ]
    assert any("completeness" in issue.message for issue in result.issues)


def make_canonical() -> object:
    from syncope.domain.paths.models import CanonicalPath, RelativePath

    return CanonicalPath(slot="music", path=RelativePath(PurePosixPath("Artist")))


def test_scan_reports_symlinks_and_missing_roots_as_issues() -> None:
    gateway = FakeGateway()
    gateway.add_root(CONFIGURED, PHYSICAL)
    gateway.put_symlink(PHYSICAL + "/link")
    gateway.put_file(PHYSICAL + "/ok.mp3", b"ok")
    device = make_device(
        roots=(
            DeviceRoot(raw=CONFIGURED, slot="music"),
            DeviceRoot(raw="/sdcard/Missing", slot="music"),
        )
    )
    adapter = AndroidDevice(device, serial="SERIAL", gateway=gateway)

    result = asyncio.run(adapter.full_scan())

    assert result.complete is False
    assert [entry.raw_path for entry in result.entries] == [CONFIGURED + "/ok.mp3"]
    kinds = {issue.kind.value for issue in result.issues}
    assert "unsafe_object" in kinds
    assert "not_found" in kinds


def test_scan_scoped_missing_folder_is_a_complete_empty_observation() -> None:
    _gateway, adapter = make_gateway()

    result = asyncio.run(adapter.scan(make_canonical_for("Absent")))

    assert result.complete is True
    assert result.entries == ()


def make_canonical_for(relative: str) -> object:
    from syncope.domain.paths.models import CanonicalPath, RelativePath

    return CanonicalPath(slot="music", path=RelativePath(PurePosixPath(relative)))


def test_scan_rejects_unknown_slot_excluded_path_and_outside_location() -> None:
    gateway, adapter = make_gateway()
    device = make_device(excluded=(DeviceRoot(raw=CONFIGURED + "/Temp", slot="music"),))
    excluded_adapter = AndroidDevice(device, serial="SERIAL", gateway=gateway)
    from syncope.domain.paths.models import CanonicalPath, RelativePath

    with pytest.raises(AdbBoundaryError):
        asyncio.run(adapter.scan(CanonicalPath(slot="other", path=RelativePath(PurePosixPath("Artist")))))
    with pytest.raises(AdbExcludedPathError):
        asyncio.run(excluded_adapter.scan(make_canonical_for("Temp")))
    with pytest.raises(AdbBoundaryError):
        asyncio.run(adapter.exists(make_location("/storage/other/file.mp3")))
    with pytest.raises(AdbBoundaryError):
        asyncio.run(adapter.exists(make_location(CONFIGURED)))


def test_snapshot_records_exclusions_scope_and_zero_mtime() -> None:
    gateway, adapter = make_gateway()
    gateway.put_file(PHYSICAL + "/zero.mp3", b"z", mtime=0)

    result = asyncio.run(adapter.take_snapshot())

    assert result.snapshot.complete is False
    assert result.snapshot.scope == (CONFIGURED,)
    assert result.snapshot.entries[0].modified_at == EPOCH
    assert result.snapshot.entries[0].size == 1
    assert any("completeness" in issue.message for issue in result.issues)


def test_targeted_snapshot_keeps_absent_paths_and_rejects_directories() -> None:
    gateway, adapter = make_gateway()
    gateway.put_file(PHYSICAL + "/a.mp3", b"a", mtime=5)
    gateway.mkdir(PHYSICAL + "/folder")
    existing = make_location(CONFIGURED + "/a.mp3")
    missing = make_location(CONFIGURED + "/missing.mp3")
    folder = make_location(CONFIGURED + "/folder")

    result = asyncio.run(adapter.take_snapshot_for([existing, missing]))

    assert result.snapshot.complete is True
    assert result.snapshot.scope == (existing.raw_path, missing.raw_path)
    assert [entry.location.raw_path for entry in result.snapshot.entries] == [existing.raw_path]

    directory_result = asyncio.run(adapter.take_snapshot_for([folder]))
    assert directory_result.snapshot.complete is False
    assert directory_result.issues[0].kind.value == "unsupported_object"


def test_exists_and_read_slice_are_binary_safe_and_strict() -> None:
    gateway, adapter = make_gateway()
    gateway.put_file(PHYSICAL + "/a.bin", b"0123456789", mtime=3)
    gateway.mkdir(PHYSICAL + "/folder")
    gateway.put_symlink(PHYSICAL + "/link")

    assert asyncio.run(adapter.exists(make_location(CONFIGURED + "/a.bin"))) is True
    assert asyncio.run(adapter.exists(make_location(CONFIGURED + "/missing.bin"))) is False
    with pytest.raises(AdbNotAFileError):
        asyncio.run(adapter.exists(make_location(CONFIGURED + "/folder")))
    with pytest.raises(AdbUnsafePathError):
        asyncio.run(adapter.exists(make_location(CONFIGURED + "/link")))
    with pytest.raises(AdbNotFoundError):
        asyncio.run(adapter.read_slice(make_location(CONFIGURED + "/missing.bin"), 0, 1))

    assert asyncio.run(adapter.read_slice(make_location(CONFIGURED + "/a.bin"), 0, 4)) == b"0123"
    assert asyncio.run(adapter.read_slice(make_location(CONFIGURED + "/a.bin"), 8, 100)) == b"89"
    assert asyncio.run(adapter.read_slice(make_location(CONFIGURED + "/a.bin"), 100, 4)) == b""
    assert asyncio.run(adapter.read_slice(make_location(CONFIGURED + "/a.bin"), 0, 0)) == b""
    with pytest.raises(AdbConfigurationError):
        asyncio.run(adapter.read_slice(make_location(CONFIGURED + "/a.bin"), -1, 1))


def test_root_mapping_change_requires_a_new_adapter() -> None:
    gateway, adapter = make_gateway()
    gateway.put_file(PHYSICAL + "/a.mp3", b"a")
    asyncio.run(adapter.exists(make_location(CONFIGURED + "/a.mp3")))

    gateway.roots[CONFIGURED] = "/storage/emulated/0/Other"

    with pytest.raises(AdbRootMappingChangedError):
        asyncio.run(adapter.exists(make_location(CONFIGURED + "/a.mp3")))


def test_missing_root_snapshot_reports_an_issue() -> None:
    gateway = FakeGateway()
    gateway.add_root("/sdcard/Music", PHYSICAL)
    device = make_device(roots=(DeviceRoot(raw="/sdcard/Missing", slot="music"),))
    adapter = AndroidDevice(device, serial="SERIAL", gateway=gateway)

    result = asyncio.run(adapter.take_snapshot())

    assert result.snapshot.complete is False
    assert result.issues[0].kind.value == "not_found"


def test_missing_stat_v2_fails_closed_instead_of_using_legacy_widths() -> None:
    gateway, adapter = make_gateway()
    gateway.features_value = frozenset({"shell_v2"})

    with pytest.raises(AdbUnsupportedCapabilityError):
        asyncio.run(adapter.full_scan())


def test_stat_v2_without_ls_v2_keeps_direct_operations_but_refuses_library_scan() -> None:
    gateway, adapter = make_gateway()
    gateway.features_value = frozenset({"stat_v2", "shell_v2"})

    with pytest.raises(AdbUnsupportedCapabilityError):
        asyncio.run(adapter.full_scan())
    assert asyncio.run(adapter.exists(location_for("missing.mp3"))) is False


def test_snapshot_keeps_64_bit_sizes_above_four_gibibytes() -> None:
    gateway, adapter = make_gateway()
    node = gateway.put_file(PHYSICAL + "/large.bin", b"x")
    node.size_override = 5 * 1024**3

    result = asyncio.run(adapter.take_snapshot_for([location_for("large.bin")]))

    assert result.snapshot.complete is True
    assert result.snapshot.entries[0].size == 5 * 1024**3


def test_empty_targeted_snapshot_does_not_touch_the_device() -> None:
    gateway, adapter = make_gateway()
    gateway.fail_transport = True

    result = asyncio.run(adapter.take_snapshot_for([]))

    assert result.snapshot.complete is True
    assert result.snapshot.scope == ()
    assert gateway.shell_calls == []


def test_scan_reports_unrepresentable_names_without_aborting() -> None:
    gateway, adapter = make_gateway()
    gateway.put_file(PHYSICAL + "/bad\udcffname", b"x")
    gateway.put_file(PHYSICAL + "/line\nbreak", b"y")
    gateway.put_file(PHYSICAL + "/ok.bin", b"z")

    result = asyncio.run(adapter.full_scan())

    assert result.complete is False
    assert [entry.raw_path for entry in result.entries] == [CONFIGURED + "/ok.bin"]
    unsupported = [issue for issue in result.issues if issue.kind.value == "unsupported_object"]
    assert len(unsupported) == 2
    assert any("completeness" in issue.message for issue in result.issues)


def test_progress_is_monotonic_and_terminal() -> None:
    gateway = FakeGateway()
    gateway.add_root(CONFIGURED, PHYSICAL)
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway, progress_interval=0.001)
    gateway.mkdir(PHYSICAL + "/Artist")
    for index in range(4):
        gateway.put_file(PHYSICAL + f"/Artist/{index}.mp3", b"x")
    events: list[ScanProgress] = []

    async def callback(progress: ScanProgress) -> None:
        events.append(progress)

    result = asyncio.run(adapter.full_scan(on_progress=callback))

    assert result.complete is False
    assert events[0].phase is ScanPhase.STARTED
    assert events[-1].phase is ScanPhase.COMPLETED
    assert events[-1].complete is False
    assert events[-1].files == len(result.entries)
    for previous, current in itertools.pairwise(events):
        assert current.directories >= previous.directories
        assert current.files >= previous.files
        assert current.issues >= previous.issues


def test_missing_nested_root_is_reported_even_when_parent_is_scanned() -> None:
    gateway = FakeGateway()
    outer = "/sdcard/Music"
    inner = "/sdcard/Music/Sub"
    gateway.add_root(outer, "/storage/emulated/0/Music")
    gateway.add_root(inner, "/storage/emulated/0/Music/Sub")
    gateway.put_file("/storage/emulated/0/Music/a.mp3", b"a")
    device = make_device(
        roots=(
            DeviceRoot(raw=outer, slot="music"),
            DeviceRoot(raw=inner, slot="music"),
        )
    )
    adapter = AndroidDevice(device, serial="SERIAL", gateway=gateway)

    result = asyncio.run(adapter.full_scan())

    assert result.complete is False
    assert any(issue.path == inner for issue in result.issues)


def test_root_disappearing_after_chain_check_is_an_issue_not_absence() -> None:
    gateway, adapter = make_gateway()
    removed = False

    def hook(path: str) -> None:
        nonlocal removed
        if path == PHYSICAL + "/missing.mp3" and not removed:
            removed = True
            gateway.nodes.pop(PHYSICAL, None)

    gateway.stat_hook = hook

    result = asyncio.run(adapter.take_snapshot_for([location_for("missing.mp3")]))

    assert result.snapshot.complete is False
    assert any(issue.kind.value == "io_error" for issue in result.issues)


def test_progress_callback_failure_propagates() -> None:
    gateway = FakeGateway()
    gateway.add_root(CONFIGURED, PHYSICAL)
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway, progress_interval=0.001)
    for index in range(30):
        gateway.put_file(PHYSICAL + f"/{index}.mp3", b"x")

    async def callback(progress: ScanProgress) -> None:
        if progress.phase is ScanPhase.COMPLETED:
            raise RuntimeError("callback failed")

    with pytest.raises(RuntimeError, match="callback failed"):
        asyncio.run(adapter.full_scan(on_progress=callback))
