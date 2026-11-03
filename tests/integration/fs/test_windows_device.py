"""Integration tests for the Windows filesystem transport."""

from __future__ import annotations

import asyncio
import itertools
import subprocess
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot
from syncope.domain.devices.scan import FilePrecondition, ScanPhase, ScanProgress
from syncope.domain.paths.models import CanonicalPath, DeviceLocation, RelativePath
from syncope.domain.snapshots.compare import compare_snapshots
from syncope.domain.snapshots.errors import SnapshotCoverageError
from syncope.infra.fs.errors import (
    DeviceAlreadyExistsError,
    DeviceBoundaryError,
    DeviceConfigurationError,
    DeviceExcludedPathError,
    DeviceNotADirectoryError,
    DeviceNotAFileError,
    DeviceNotFoundError,
    DevicePreconditionError,
    DeviceRootUnavailableError,
    DeviceUnsafePathError,
)
from syncope.infra.fs.windows import _paths, _win32
from syncope.infra.fs.windows_device import WindowsDevice

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows filesystem adapter")


def make_device(root: Path, *, excluded: tuple[Path, ...] = (), slots: dict[Path, str] | None = None) -> Device:
    resolved_slots = {root: "music"} if slots is None else slots
    roots = tuple(DeviceRoot(raw=str(path), slot=slot) for path, slot in resolved_slots.items())
    target = roots[0]
    excluded_roots = tuple(DeviceRoot(raw=str(path), slot="music") for path in excluded)
    return Device(
        device_id=DeviceId("pc"),
        kind=DeviceKind.WINDOWS,
        roots=roots,
        target_root=target,
        excluded=excluded_roots,
    )


def make_location(root: Path, relative: str) -> DeviceLocation:
    return DeviceLocation(device_id=DeviceId("pc"), raw_path=str(root / relative))


def make_precondition(path: Path) -> FilePrecondition:
    stat = path.stat()
    return FilePrecondition.from_timestamp_ns(stat.st_size, stat.st_mtime_ns)


def make_canonical(relative: str, slot: str = "music") -> CanonicalPath:
    return CanonicalPath(slot=slot, path=RelativePath(PurePosixPath(relative)))


def make_junction(link: Path, target: Path) -> None:
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.skip(f"junction creation is not available: {result.stderr or result.stdout}")


def test_full_scan_lists_files_and_skips_exclusions(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    (root / "Artist").mkdir(parents=True)
    (root / "Temp").mkdir()
    (root / "Artist" / "a.mp3").write_bytes(b"a")
    (root / "b.txt").write_bytes(b"bb")
    (root / "Temp" / "hidden.txt").write_bytes(b"hidden")
    adapter = WindowsDevice(make_device(root, excluded=(root / "Temp",)))

    result = asyncio.run(adapter.full_scan())

    assert result.complete is True
    assert [entry.raw_path for entry in result.entries] == [
        str(root / "Artist" / "a.mp3"),
        str(root / "b.txt"),
    ]


def test_full_scan_returns_partial_results_for_missing_roots(tmp_path: Path) -> None:
    first = tmp_path / "First"
    first.mkdir()
    (first / "a.mp3").write_bytes(b"a")
    missing = tmp_path / "Missing"
    adapter = WindowsDevice(make_device(first, slots={first: "music", missing: "music"}))

    result = asyncio.run(adapter.full_scan())

    assert result.complete is False
    assert [entry.raw_path for entry in result.entries] == [str(first / "a.mp3")]
    assert [issue.path for issue in result.issues] == [str(missing)]


def test_nested_roots_do_not_duplicate_results(tmp_path: Path) -> None:
    outer = tmp_path / "Outer"
    inner = outer / "Inner"
    inner.mkdir(parents=True)
    (outer / "a.mp3").write_bytes(b"a")
    (inner / "b.mp3").write_bytes(b"b")
    adapter = WindowsDevice(make_device(outer, slots={outer: "music", inner: "music"}))

    result = asyncio.run(adapter.full_scan())

    assert result.complete is True
    assert [entry.raw_path for entry in result.entries] == [str(outer / "a.mp3"), str(inner / "b.mp3")]


def test_scan_fans_out_across_slot_roots(tmp_path: Path) -> None:
    first = tmp_path / "First"
    second = tmp_path / "Second"
    (first / "Artist").mkdir(parents=True)
    (second / "Artist").mkdir(parents=True)
    (first / "Artist" / "a.mp3").write_bytes(b"a")
    (second / "Artist" / "b.mp3").write_bytes(b"b")
    device = make_device(first, slots={first: "music", second: "music"})
    adapter = WindowsDevice(device)

    result = asyncio.run(adapter.scan(make_canonical("Artist")))

    assert result.complete is True
    assert [entry.raw_path for entry in result.entries] == [
        str(first / "Artist" / "a.mp3"),
        str(second / "Artist" / "b.mp3"),
    ]


def test_scan_rejects_unknown_slot_and_file_target(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    root.mkdir()
    (root / "file.txt").write_bytes(b"x")
    adapter = WindowsDevice(make_device(root))

    with pytest.raises(DeviceBoundaryError):
        asyncio.run(adapter.scan(make_canonical("Artist", slot="other")))
    with pytest.raises(DeviceNotADirectoryError):
        asyncio.run(adapter.scan(make_canonical("file.txt")))


def test_excluded_canonical_path_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    (root / "Temp").mkdir(parents=True)
    adapter = WindowsDevice(make_device(root, excluded=(root / "Temp",)))

    with pytest.raises(DeviceExcludedPathError):
        asyncio.run(adapter.scan(make_canonical("Temp")))


def test_full_snapshot_records_exclusions_and_scope(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    (root / "Temp").mkdir(parents=True)
    (root / "a.mp3").write_bytes(b"a")
    (root / "Temp" / "hidden.txt").write_bytes(b"hidden")
    adapter = WindowsDevice(make_device(root, excluded=(root / "Temp",)))

    result = asyncio.run(adapter.take_snapshot())

    assert result.snapshot.complete is True
    assert [entry.location.raw_path for entry in result.snapshot.entries] == [str(root / "a.mp3")]
    assert result.snapshot.scope == (str(root),)
    assert result.snapshot.excluded == (str(root / "Temp"),)
    assert compare_snapshots(result.snapshot, result.snapshot).added == ()


def test_scoped_snapshot_is_complete_when_a_sibling_is_unsafe(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    (root / "Artist").mkdir(parents=True)
    outside = tmp_path / "Outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret")
    (root / "Artist" / "a.mp3").write_bytes(b"a")
    make_junction(root / "Bad", outside)
    adapter = WindowsDevice(make_device(root))

    full = asyncio.run(adapter.take_snapshot())
    scoped = asyncio.run(adapter.take_snapshot(make_canonical("Artist")))

    assert full.snapshot.complete is False
    assert any(issue.kind.value == "unsafe_object" for issue in full.issues)
    assert scoped.snapshot.complete is True
    assert [entry.location.raw_path for entry in scoped.snapshot.entries] == [str(root / "Artist" / "a.mp3")]
    with pytest.raises(SnapshotCoverageError):
        compare_snapshots(full.snapshot, full.snapshot)


def test_targeted_snapshot_keeps_absent_locations_in_scope(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    root.mkdir()
    (root / "a.mp3").write_bytes(b"a")
    existing = make_location(root, "a.mp3")
    missing = make_location(root, "missing.mp3")
    adapter = WindowsDevice(make_device(root))

    result = asyncio.run(adapter.take_snapshot_for([existing, missing]))

    assert result.snapshot.complete is True
    assert result.snapshot.scope == (existing.raw_path, missing.raw_path)
    assert [entry.location.raw_path for entry in result.snapshot.entries] == [existing.raw_path]

    excluded = tmp_path / "Music" / "Temp"
    excluded.mkdir()
    excluded_adapter = WindowsDevice(make_device(root, excluded=(excluded,)))
    with pytest.raises(DeviceExcludedPathError):
        asyncio.run(excluded_adapter.take_snapshot_for([make_location(root, "Temp")]))
    with pytest.raises(DeviceExcludedPathError):
        asyncio.run(excluded_adapter.exists(make_location(root, "Temp/file.txt")))


def test_scoped_snapshot_of_absent_folder_is_a_complete_empty_observation(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    root.mkdir()
    adapter = WindowsDevice(make_device(root))

    result = asyncio.run(adapter.take_snapshot(make_canonical("Absent")))

    assert result.snapshot.complete is True
    assert result.snapshot.entries == ()
    assert result.snapshot.scope == (str(root / "Absent"),)


def test_targeted_snapshot_accepts_an_empty_request(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    root.mkdir()
    adapter = WindowsDevice(make_device(root))

    result = asyncio.run(adapter.take_snapshot_for([]))

    assert result.snapshot.complete is True
    assert result.snapshot.entries == ()
    assert result.snapshot.scope == ()


def test_targeted_directory_is_reported_as_an_issue(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    (root / "folder").mkdir(parents=True)
    adapter = WindowsDevice(make_device(root))

    result = asyncio.run(adapter.take_snapshot_for([make_location(root, "folder")]))

    assert result.snapshot.complete is False
    assert result.issues[0].kind.value == "unsupported_object"


def test_exists_and_read_slice(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    root.mkdir()
    (root / "a.bin").write_bytes(b"0123456789")
    adapter = WindowsDevice(make_device(root))

    assert asyncio.run(adapter.exists(make_location(root, "a.bin"))) is True
    assert asyncio.run(adapter.exists(make_location(root, "missing.bin"))) is False
    assert asyncio.run(adapter.exists(make_location(root, "missing"))) is False
    (root / "folder").mkdir()
    with pytest.raises(DeviceNotAFileError):
        asyncio.run(adapter.exists(make_location(root, "folder")))

    assert asyncio.run(adapter.read_slice(make_location(root, "a.bin"), 0, 4)) == b"0123"
    assert asyncio.run(adapter.read_slice(make_location(root, "a.bin"), 8, 100)) == b"89"
    assert asyncio.run(adapter.read_slice(make_location(root, "a.bin"), 100, 4)) == b""
    assert asyncio.run(adapter.read_slice(make_location(root, "a.bin"), 0, 0)) == b""
    with pytest.raises(DeviceConfigurationError):
        asyncio.run(adapter.read_slice(make_location(root, "a.bin"), -1, 1))

    missing_device = make_device(tmp_path / "Missing")
    with pytest.raises(DeviceRootUnavailableError):
        asyncio.run(WindowsDevice(missing_device).exists(make_location(tmp_path / "Missing", "a.bin")))


def test_push_pull_and_remove_with_preconditions(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    root.mkdir()
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    target = make_location(root, "nested/target.bin")
    adapter = WindowsDevice(make_device(root))
    expected = make_precondition(source)

    asyncio.run(adapter.push(source, target, expected=expected))

    assert (root / "nested" / "target.bin").read_bytes() == b"payload"
    assert make_precondition(root / "nested" / "target.bin") == FilePrecondition(expected.size, expected.modified_at)
    assert list(root.rglob(".syncope-*.tmp")) == []

    with pytest.raises(DeviceAlreadyExistsError):
        asyncio.run(adapter.push(source, target, expected=expected))
    with pytest.raises(DevicePreconditionError):
        asyncio.run(
            adapter.push(source, make_location(root, "other.bin"), expected=FilePrecondition(1, expected.modified_at))
        )
    (root / "folder").mkdir()
    with pytest.raises(DeviceAlreadyExistsError):
        asyncio.run(adapter.push(source, make_location(root, "folder"), expected=expected))

    local = tmp_path / "copy.bin"
    remote_expected = make_precondition(root / "nested" / "target.bin")
    asyncio.run(adapter.pull(target, local, expected=remote_expected))

    assert local.read_bytes() == b"payload"
    with pytest.raises(DeviceAlreadyExistsError):
        asyncio.run(adapter.pull(target, local, expected=remote_expected))

    with pytest.raises(DevicePreconditionError):
        asyncio.run(adapter.remove(target, expected=FilePrecondition(1, remote_expected.modified_at)))
    assert (root / "nested" / "target.bin").exists()

    asyncio.run(adapter.remove(target, expected=remote_expected))
    assert not (root / "nested" / "target.bin").exists()
    with pytest.raises(DeviceNotFoundError):
        asyncio.run(adapter.remove(target, expected=remote_expected))


def test_scan_skips_reserved_service_temp_files_and_keeps_unrelated_dotfiles(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    root.mkdir()
    (root / "a.mp3").write_bytes(b"a")
    (root / (".syncope-" + "a" * 32 + ".tmp")).write_bytes(b"temp")
    (root / (".syncope-" + "b" * 32)).mkdir()
    (root / ".syncope-unrelated").write_bytes(b"user")

    result = asyncio.run(WindowsDevice(make_device(root)).full_scan())

    assert result.complete is True
    assert [entry.raw_path for entry in result.entries] == [
        str(root / ".syncope-unrelated"),
        str(root / "a.mp3"),
    ]


@pytest.mark.xfail(
    reason=(
        "adversarial check: this Windows build allows renaming a pinned directory; "
        "handle-relative containment is tracked as a separate fix"
    ),
    strict=False,
)
def test_pinned_directory_cannot_be_replaced_by_a_junction_while_observed(tmp_path: Path) -> None:
    """Adversarial check for the in-place reparse race; not a claimed exploit.

    The pinning handle is expected to block a rename so a junction cannot take
    the observed directory name. If this test xfails, the primitive is
    reproducible and the adapter must not advertise rename containment until
    the handle-relative fix lands.
    """
    root = tmp_path / "Music"
    artist = root / "Artist"
    artist.mkdir(parents=True)
    (artist / "a.mp3").write_bytes(b"a")
    outside = tmp_path / "Outside"
    outside.mkdir()
    handles = _paths.pin_directory(PureWindowsPath(artist))
    try:
        with pytest.raises(OSError):
            artist.rename(root / "Artist-old")
        assert artist.is_dir()
    finally:
        _win32.close_all_quietly(handles)


def test_junction_paths_are_rejected_for_direct_operations(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    root.mkdir()
    outside = tmp_path / "Outside"
    outside.mkdir()
    (outside / "secret.bin").write_bytes(b"secret")
    make_junction(root / "link", outside)
    adapter = WindowsDevice(make_device(root))
    linked = make_location(root, "link/secret.bin")

    with pytest.raises(DeviceUnsafePathError):
        asyncio.run(adapter.exists(linked))
    with pytest.raises(DeviceUnsafePathError):
        asyncio.run(adapter.read_slice(linked, 0, 1))

    targeted = asyncio.run(adapter.take_snapshot_for([linked]))
    assert targeted.snapshot.complete is False
    assert targeted.issues[0].kind.value == "unsafe_object"


def test_progress_events_are_monotonic_and_terminal(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    (root / "Artist").mkdir(parents=True)
    for index in range(5):
        (root / "Artist" / f"{index}.mp3").write_bytes(b"x")
    adapter = WindowsDevice(make_device(root))
    events: list[ScanProgress] = []

    async def callback(progress: ScanProgress) -> None:
        asyncio.get_running_loop()
        events.append(progress)

    result = asyncio.run(adapter.full_scan(on_progress=callback))

    assert result.complete is True
    assert events[0].phase is ScanPhase.STARTED
    assert events[-1].phase is ScanPhase.COMPLETED
    assert events[-1].complete is True
    assert events[-1].files == len(result.entries)
    assert any(event.phase is ScanPhase.RUNNING for event in events)
    for previous, current in itertools.pairwise(events):
        assert current.directories >= previous.directories
        assert current.files >= previous.files
        assert current.issues >= previous.issues


def test_scan_cancellation_returns_promptly(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    root.mkdir()
    for index in range(200):
        (root / f"{index}.bin").write_bytes(b"x")
    adapter = WindowsDevice(make_device(root))

    async def scenario() -> None:
        running = asyncio.Event()
        release = asyncio.Event()

        async def callback(progress: ScanProgress) -> None:
            if progress.phase is ScanPhase.RUNNING:
                running.set()
                await release.wait()

        task = asyncio.create_task(adapter.full_scan(on_progress=callback))
        await asyncio.wait_for(running.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)

    asyncio.run(scenario())


def test_progress_callback_failure_propagates(tmp_path: Path) -> None:
    root = tmp_path / "Music"
    root.mkdir()
    for index in range(200):
        (root / f"{index}.bin").write_bytes(b"x")
    adapter = WindowsDevice(make_device(root))

    async def callback(progress: ScanProgress) -> None:
        if progress.phase is ScanPhase.RUNNING:
            raise RuntimeError("callback failed")

    with pytest.raises(RuntimeError, match="callback failed"):
        asyncio.run(adapter.full_scan(on_progress=callback))
