"""Opt-in stress checks for the Android transport against a disposable root."""

from __future__ import annotations

import asyncio
import hashlib
import os
import shlex
import uuid
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import pytest

from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import CanonicalPath, DeviceLocation, RelativePath
from syncope.infra.adb.android_device import AndroidDevice
from syncope.infra.adb.errors import AdbAlreadyExistsError, AdbConfigurationError

pytestmark = [
    pytest.mark.hardware,
    pytest.mark.skipif(
        not os.environ.get("SYNCOPE_ANDROID_SERIAL") or not os.environ.get("SYNCOPE_ANDROID_ROOT"),
        reason="set SYNCOPE_ANDROID_SERIAL and SYNCOPE_ANDROID_ROOT to run hardware checks",
    ),
]

ROOT = os.environ.get("SYNCOPE_ANDROID_ROOT", "/sdcard/SyncopeStress").rstrip("/")
SERIAL = os.environ.get("SYNCOPE_ANDROID_SERIAL", "")
SLOT = "stress"


def make_adapter() -> AndroidDevice:
    root = DeviceRoot(raw=ROOT, slot=SLOT)
    device = Device(
        device_id=DeviceId("hardware-stress"),
        kind=DeviceKind.ANDROID,
        roots=(root,),
        target_root=root,
    )
    return AndroidDevice(device, serial=SERIAL, scan_workers=8, max_connections=6, progress_interval=0.05)


def location(relative: str) -> DeviceLocation:
    return DeviceLocation(device_id=DeviceId("hardware-stress"), raw_path=f"{ROOT}/{relative}")


def precondition(path: Path) -> FilePrecondition:
    stat = path.stat()
    return FilePrecondition.from_timestamp_ns(stat.st_size, stat.st_mtime_ns)


def set_mtime(path: Path, seconds: int, fraction_ns: int = 0) -> None:
    value = seconds * 1_000_000_000 + fraction_ns
    os.utime(path, ns=(value, value))


def test_special_names_binary_content_no_overwrite_and_slices(tmp_path: Path) -> None:
    adapter = make_adapter()
    directory = f"{ROOT}/special-{uuid.uuid4().hex}"
    source = tmp_path / "source.bin"
    payload = bytes(range(256)) * 37 + b"\x00\xff\x00"
    source.write_bytes(payload)
    set_mtime(source, 1_700_000_000, 123_456_789)
    expected = precondition(source)
    names = [
        "space name.mp3",
        "  leading and trailing  .bin",
        "single'quote.bin",
        "back`tick.bin",
        "semi;colon.bin",
        "amp&amp.bin",
        "dollar$var.bin",
        "bracket[1].bin",
        "Музыка 🎵 日本語.bin",
        "-leading-dash.bin",
        "percent%hash#at@excl!.bin",
        "parens(1)+plus=equals,comma.bin",
    ]

    async def scenario() -> None:
        try:
            for index, name in enumerate(names):
                remote = location(f"special-{directory.rsplit('-', 1)[-1]}/{name}")
                await adapter.push(source, remote, expected=expected)
                assert await adapter.exists(remote)
                assert await adapter.read_slice(remote, 10, 37) == payload[10:47]
                snapshot = await adapter.take_snapshot_for([remote])
                assert snapshot.snapshot.complete
                entry = snapshot.snapshot.entries[0]
                local = tmp_path / f"copy-{index}.bin"
                await adapter.pull(
                    remote,
                    local,
                    expected=FilePrecondition(size=entry.size, modified_at=entry.modified_at),
                )
                assert local.read_bytes() == payload
                assert int(local.stat().st_mtime) == 1_700_000_000
                await adapter.remove(
                    remote,
                    expected=FilePrecondition(size=entry.size, modified_at=entry.modified_at),
                )
            race = location(f"special-{directory.rsplit('-', 1)[-1]}/race.bin")
            results = await asyncio.gather(
                adapter.push(source, race, expected=expected),
                adapter.push(source, race, expected=expected),
                return_exceptions=True,
            )
            assert sum(item is None for item in results) == 1
            assert sum(isinstance(item, AdbAlreadyExistsError) for item in results) == 1
        finally:
            await adapter._gateway.shell(f"rm -rf {shlex.quote(directory)}")
            await adapter.close()

    asyncio.run(scenario())


def test_sparse_large_file_and_zero_mtime(tmp_path: Path) -> None:
    adapter = make_adapter()
    directory = f"{ROOT}/sparse-{uuid.uuid4().hex}"

    async def scenario() -> None:
        try:
            await adapter._gateway.shell(f"mkdir -p {shlex.quote(directory)}")
            remote = location(f"sparse-{directory.rsplit('-', 1)[-1]}/remote-sparse.bin")
            created = await adapter._gateway.shell(f"truncate -s 5G {shlex.quote(directory + '/remote-sparse.bin')}")
            if created.status != 0:
                pytest.skip("device filesystem does not support a 5 GiB sparse file")
            snapshot = await adapter.take_snapshot_for([remote])
            assert snapshot.snapshot.complete
            assert snapshot.snapshot.entries[0].size == 5 * 1024**3
            assert await adapter.read_slice(remote, 4 * 1024**3 + 123, 64) == b"\x00" * 64
            listing = await adapter.take_snapshot(
                CanonicalPath(
                    slot=SLOT,
                    path=RelativePath(PurePosixPath(f"sparse-{directory.rsplit('-', 1)[-1]}")),
                )
            )
            assert listing.snapshot.complete is False
            assert any("does not confirm" in issue.message for issue in listing.issues)
            assert listing.snapshot.entries[0].size == 5 * 1024**3

            zero_source = tmp_path / "zero.bin"
            zero_source.write_bytes(b"")
            set_mtime(zero_source, 0)
            zero_remote = location(f"sparse-{directory.rsplit('-', 1)[-1]}/zero.bin")
            await adapter.push(zero_source, zero_remote, expected=precondition(zero_source))
            zero_snapshot = await adapter.take_snapshot_for([zero_remote])
            assert zero_snapshot.snapshot.entries[0].modified_at == datetime(1970, 1, 1, tzinfo=UTC)

            local_sparse = tmp_path / "local-sparse.bin"
            with local_sparse.open("wb") as stream:
                stream.write(b"HEAD")
                stream.seek(8 * 1024 * 1024)
                stream.write(b"TAIL")
            set_mtime(local_sparse, 1_650_000_000)
            local_sparse_remote = location(f"sparse-{directory.rsplit('-', 1)[-1]}/local-sparse.bin")
            await adapter.push(local_sparse, local_sparse_remote, expected=precondition(local_sparse))
            local_sparse_copy = tmp_path / "local-sparse-copy.bin"
            local_entry = (await adapter.take_snapshot_for([local_sparse_remote])).snapshot.entries[0]
            await adapter.pull(
                local_sparse_remote,
                local_sparse_copy,
                expected=FilePrecondition(size=local_entry.size, modified_at=local_entry.modified_at),
            )
            assert local_sparse_copy.read_bytes() == local_sparse.read_bytes()
        finally:
            await adapter._gateway.shell(f"rm -rf {shlex.quote(directory)}")
            await adapter.close()

    asyncio.run(scenario())


def test_concurrent_many_files_scan_and_large_transfer(tmp_path: Path) -> None:
    adapter = make_adapter()
    directory = f"{ROOT}/batch-{uuid.uuid4().hex}"
    local_batch = tmp_path / "batch"
    local_batch.mkdir()
    count = 120
    for index in range(count):
        (local_batch / f"{index:04d}.bin").write_bytes(bytes([index % 256]) * (index % 97))
    expected = {path.name: precondition(path) for path in local_batch.iterdir()}

    large = tmp_path / "large.bin"
    large_payload = os.urandom(16 * 1024 * 1024)
    large.write_bytes(large_payload)
    set_mtime(large, 1_655_000_000)

    async def scenario() -> None:
        try:
            await adapter._gateway.shell(f"mkdir -p {shlex.quote(directory)}")

            async def push_one(path: Path) -> None:
                await adapter.push(
                    path,
                    location(f"batch-{directory.rsplit('-', 1)[-1]}/{path.name}"),
                    expected=expected[path.name],
                )

            await asyncio.gather(*(push_one(path) for path in sorted(local_batch.iterdir())))
            result = await adapter.scan(
                CanonicalPath(
                    slot=SLOT,
                    path=RelativePath(PurePosixPath(f"batch-{directory.rsplit('-', 1)[-1]}")),
                )
            )
            assert result.complete is False
            assert any("does not confirm" in issue.message for issue in result.issues)
            assert len(result.entries) == count

            large_location = location(f"batch-{directory.rsplit('-', 1)[-1]}/large.bin")
            await adapter.push(large, large_location, expected=precondition(large))
            copy = tmp_path / "large-copy.bin"
            snapshot = await adapter.take_snapshot_for([large_location])
            entry = snapshot.snapshot.entries[0]
            await adapter.pull(
                large_location,
                copy,
                expected=FilePrecondition(size=entry.size, modified_at=entry.modified_at),
            )
            assert hashlib.sha256(copy.read_bytes()).hexdigest() == hashlib.sha256(large_payload).hexdigest()

            cancel_source = tmp_path / "cancel.bin"
            cancel_source.write_bytes(os.urandom(32 * 1024 * 1024))
            cancel_location = location(f"batch-{directory.rsplit('-', 1)[-1]}/cancel.bin")
            cancel_task = asyncio.create_task(
                adapter.push(cancel_source, cancel_location, expected=precondition(cancel_source))
            )
            await asyncio.sleep(0.05)
            cancel_task.cancel()
            cancelled = False
            try:
                await cancel_task
            except asyncio.CancelledError:
                cancelled = True
            if cancelled:
                assert not await adapter.exists(cancel_location)
            leftovers = await adapter._gateway.shell(
                f"find {shlex.quote(directory)} -name '.syncope-*' -print 2>/dev/null"
            )
            assert leftovers.output == b""
        finally:
            await adapter._gateway.shell(f"rm -rf {shlex.quote(directory)}")
            await adapter.close()

    asyncio.run(scenario())


def test_long_paths_and_sync_limit(tmp_path: Path) -> None:
    adapter = make_adapter()
    directory = f"{ROOT}/paths-{uuid.uuid4().hex}"
    source = tmp_path / "payload.bin"
    source.write_bytes(b"payload")

    async def scenario() -> None:
        try:
            near = "/".join(f"segment-{index:03d}-abcdefgh" for index in range(40)) + "/file.bin"
            await adapter.push(
                source, location(f"paths-{directory.rsplit('-', 1)[-1]}/{near}"), expected=precondition(source)
            )
            assert await adapter.exists(location(f"paths-{directory.rsplit('-', 1)[-1]}/{near}"))

            too_long = "/".join(f"segment-{index:03d}-abcdefgh" for index in range(80)) + "/file.bin"
            with pytest.raises(AdbConfigurationError):
                await adapter.push(
                    source,
                    location(f"paths-{directory.rsplit('-', 1)[-1]}/{too_long}"),
                    expected=precondition(source),
                )

        finally:
            await adapter._gateway.shell(f"rm -rf {shlex.quote(directory)}")
            await adapter.close()

    asyncio.run(scenario())
