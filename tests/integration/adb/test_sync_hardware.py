"""Opt-in sync checks against a disposable real Android root."""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.infra.adb._shell import quote
from syncope.infra.adb.android_device import AndroidDevice

pytestmark = [
    pytest.mark.hardware,
    pytest.mark.skipif(
        not os.environ.get("SYNCOPE_ANDROID_SERIAL") or not os.environ.get("SYNCOPE_ANDROID_ROOT"),
        reason="set SYNCOPE_ANDROID_SERIAL and SYNCOPE_ANDROID_ROOT to run hardware checks",
    ),
]


def make_adapter() -> AndroidDevice:
    root = DeviceRoot(raw=os.environ["SYNCOPE_ANDROID_ROOT"], slot="hardware")
    device = Device(
        device_id=DeviceId("hardware"),
        kind=DeviceKind.ANDROID,
        roots=(root,),
        target_root=root,
    )
    return AndroidDevice(device, serial=os.environ["SYNCOPE_ANDROID_SERIAL"])


def make_precondition(path: Path) -> FilePrecondition:
    stat = path.stat()
    return FilePrecondition.from_timestamp_ns(stat.st_size, stat.st_mtime_ns)


def test_flat_proof_and_copy_round_trip(tmp_path: Path) -> None:
    adapter = make_adapter()
    root = os.environ["SYNCOPE_ANDROID_ROOT"].rstrip("/")
    token = uuid.uuid4().hex
    remote_dir = f"{root}/.syncope-sync-{token}"
    remote_file = f"{remote_dir}/payload.bin"
    location = DeviceLocation(device_id=DeviceId("hardware"), raw_path=remote_file)
    source = tmp_path / "payload.bin"
    source.write_bytes(b"sync-hardware")
    stamp = int(datetime(2025, 1, 2, tzinfo=UTC).timestamp())
    os.utime(source, (stamp, stamp))
    copied = tmp_path / "copy.bin"

    async def scenario() -> None:
        try:
            await adapter.push(source, location, expected=make_precondition(source))
            proof = await adapter.take_flat_proof(adapter.device.roots)
            assert proof.snapshot.complete, proof.issues
            assert remote_file in {entry.location.raw_path for entry in proof.snapshot.entries}
            snapshot = await adapter.take_snapshot_for([location])
            expected = FilePrecondition(
                size=snapshot.snapshot.entries[0].size,
                modified_at=snapshot.snapshot.entries[0].modified_at,
            )
            await adapter.pull(location, copied, expected=expected)
            assert copied.read_bytes() == source.read_bytes()
            assert int(copied.stat().st_mtime) == stamp
        finally:
            await adapter._gateway.shell(f"rm -f {quote(remote_file)} 2>/dev/null")
            await adapter._gateway.shell(f"rmdir {quote(remote_dir)} 2>/dev/null")
            await adapter.close()

    asyncio.run(scenario())
