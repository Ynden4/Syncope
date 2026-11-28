"""Guarded Android playlist replacement with an in-memory fake shell."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime
from pathlib import PurePosixPath

import pytest

from factories.adb import FakeGateway
from syncope.application.playlists.sync.models import (
    PlaylistPublishRejected,
    PlaylistPublishUncertain,
    PlaylistReplaceRequest,
)
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.infra.adb.android_device import AndroidDevice
from syncope.infra.adb.playlist_publish import AdbPlaylistPublisher

CONFIGURED = "/sdcard/Music"
PHYSICAL = "/storage/emulated/0/Music"
PLAYLIST = f"{CONFIGURED}/Playlists/Mix.m3u8"


def make_device() -> Device:
    root = DeviceRoot(raw=CONFIGURED, slot="music")
    return Device(
        device_id=DeviceId("phone"),
        kind=DeviceKind.ANDROID,
        roots=(root,),
        target_root=root,
    )


def make_location(raw: str = PLAYLIST) -> DeviceLocation:
    return DeviceLocation(device_id=DeviceId("phone"), raw_path=raw)


def make_gateway() -> FakeGateway:
    gateway = FakeGateway()
    gateway.add_root(CONFIGURED, PHYSICAL)
    gateway.mkdirs(PHYSICAL + "/Playlists")
    return gateway


def precondition(node) -> FilePrecondition:
    return FilePrecondition(
        size=node.stat.size,
        modified_at=datetime.fromtimestamp(node.mtime, UTC),
    )


def request(original: bytes, output: bytes, *, modified_at: datetime) -> PlaylistReplaceRequest:
    return PlaylistReplaceRequest(
        location=make_location(),
        expected=FilePrecondition(size=len(original), modified_at=modified_at),
        original_sha256=hashlib.sha256(original).hexdigest(),
        output=output,
        output_sha256=hashlib.sha256(output).hexdigest(),
    )


def test_guarded_replace_probes_and_uses_only_no_copy_mv() -> None:
    gateway = make_gateway()
    original = b"#EXTM3U\nold\n"
    node = gateway.put_file(PHYSICAL + "/Playlists/Mix.m3u8", original, mtime=1_700_000_000)
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)
    publisher = AdbPlaylistPublisher(adapter)
    output = b"#EXTM3U\nnew\n"
    location = make_location()

    assert asyncio.run(publisher.supports(location))
    asyncio.run(publisher.replace(request(original, output, modified_at=datetime.fromtimestamp(node.mtime, UTC))))

    assert gateway.node(PHYSICAL + "/Playlists/Mix.m3u8").data == output
    assert any(command.startswith("mv --no-copy -fT -- ") for command in gateway.shell_calls)
    assert not any(".syncope-playlist-stage-" in path for path in gateway.nodes)
    assert not any(".syncope-playlist-probe-" in path for path in gateway.nodes)


def test_unsupported_probe_keeps_the_original_and_reports_no_support() -> None:
    gateway = make_gateway()
    gateway.rename_supported = False
    original = b"#EXTM3U\nold\n"
    node = gateway.put_file(PHYSICAL + "/Playlists/Mix.m3u8", original, mtime=1_700_000_000)
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)
    publisher = AdbPlaylistPublisher(adapter)

    assert asyncio.run(publisher.supports(make_location())) is False
    with pytest.raises(PlaylistPublishRejected):
        asyncio.run(
            publisher.replace(
                request(b"#EXTM3U\nold\n", b"#EXTM3U\nnew\n", modified_at=datetime.fromtimestamp(node.mtime, UTC))
            )
        )
    assert gateway.node(PHYSICAL + "/Playlists/Mix.m3u8").data == original


def test_stale_original_is_rejected_before_dispatch() -> None:
    gateway = make_gateway()
    original = b"#EXTM3U\nold\n"
    node = gateway.put_file(PHYSICAL + "/Playlists/Mix.m3u8", original, mtime=1_700_000_000)
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)
    publisher = AdbPlaylistPublisher(adapter)
    stale = request(original, b"#EXTM3U\nnew\n", modified_at=datetime.fromtimestamp(node.mtime, UTC))
    node.data = b"#EXTM3U\nchanged\n"

    with pytest.raises(PlaylistPublishRejected):
        asyncio.run(publisher.replace(stale))
    assert gateway.node(PHYSICAL + "/Playlists/Mix.m3u8").data == b"#EXTM3U\nchanged\n"


def test_stage_rename_error_after_effect_is_uncertain() -> None:
    gateway = make_gateway()
    original = b"#EXTM3U\nold\n"
    node = gateway.put_file(PHYSICAL + "/Playlists/Mix.m3u8", original, mtime=1_700_000_000)
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)
    publisher = AdbPlaylistPublisher(adapter)
    pending = request(original, b"#EXTM3U\nnew\n", modified_at=datetime.fromtimestamp(node.mtime, UTC))
    assert asyncio.run(publisher.supports(make_location()))
    gateway.stage_rename_uncertain = True
    with pytest.raises(PlaylistPublishUncertain):
        asyncio.run(publisher.replace(pending))
    assert gateway.node(PHYSICAL + "/Playlists/Mix.m3u8").data == b"#EXTM3U\nnew\n"


def test_stage_rename_cancellation_after_dispatch_is_uncertain() -> None:
    gateway = make_gateway()
    original = b"#EXTM3U\nold\n"
    node = gateway.put_file(PHYSICAL + "/Playlists/Mix.m3u8", original, mtime=1_700_000_000)
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)
    publisher = AdbPlaylistPublisher(adapter)
    pending = request(original, b"#EXTM3U\nnew\n", modified_at=datetime.fromtimestamp(node.mtime, UTC))
    assert asyncio.run(publisher.supports(make_location()))
    gateway.stage_rename_cancelled = True
    with pytest.raises(PlaylistPublishUncertain):
        asyncio.run(publisher.replace(pending))
    assert gateway.node(PHYSICAL + "/Playlists/Mix.m3u8").data == b"#EXTM3U\nnew\n"


def test_directory_and_symlink_targets_are_not_supported() -> None:
    gateway = make_gateway()
    gateway.mkdir(PHYSICAL + "/Playlists/Folder.m3u8")
    gateway.put_symlink(PHYSICAL + "/Playlists/Link.m3u8")
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)
    publisher = AdbPlaylistPublisher(adapter)

    assert asyncio.run(publisher.supports(make_location(f"{CONFIGURED}/Playlists/Folder.m3u8"))) is False
    assert asyncio.run(publisher.supports(make_location(f"{CONFIGURED}/Playlists/Link.m3u8"))) is False
    assert not any(
        PurePosixPath(path).name == "payload" for path in gateway.nodes if ".syncope-playlist-stage-" in path
    )
