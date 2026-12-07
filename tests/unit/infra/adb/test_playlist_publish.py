"""Guarded Android playlist replacement with an in-memory fake shell."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime
from pathlib import PurePosixPath

import pytest

from factories.adb import FakeGateway
from syncope.application.playlists.sync.models import PlaylistReplaceRequest
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.errors import PlaylistPublishRejected, PlaylistPublishUncertain
from syncope.infra.adb.android_device import AndroidDevice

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
    publisher = adapter.playlist_publisher()
    output = b"#EXTM3U\nnew\n"
    location = make_location()

    assert asyncio.run(publisher.supports(location))
    asyncio.run(publisher.replace(request(original, output, modified_at=datetime.fromtimestamp(node.mtime, UTC))))

    assert gateway.node(PHYSICAL + "/Playlists/Mix.m3u8").data == output
    assert any(command.startswith("mv --no-copy -fT -- ") for command in gateway.shell_calls)
    assert not any(".syncope-playlist-stage-" in path for path in gateway.nodes)
    assert not any(".syncope-playlist-probe-" in path for path in gateway.nodes)


def test_create_publishes_missing_playlist_without_copy_or_replacement() -> None:
    gateway = make_gateway()
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)
    publisher = adapter.playlist_publisher()
    target = make_location(f"{CONFIGURED}/New/Mix.m3u8")
    content = b"#EXTM3U\nnew\n"

    assert asyncio.run(publisher.supports_create(target))
    asyncio.run(publisher.create(target, content))

    created = gateway.node(f"{PHYSICAL}/New/Mix.m3u8")
    assert created is not None and created.data == content
    assert any(command.startswith("ln -T ") for command in gateway.shell_calls)
    assert not any(".syncope-playlist-stage-" in path for path in gateway.nodes)
    assert not any(".syncope-playlist-probe-create-" in path for path in gateway.nodes)


def test_create_never_replaces_an_occupied_target() -> None:
    gateway = make_gateway()
    gateway.put_file(PHYSICAL + "/Playlists/Mix.m3u8", b"foreign", mtime=1_700_000_000)
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)
    publisher = adapter.playlist_publisher()

    with pytest.raises(PlaylistPublishRejected):
        asyncio.run(publisher.create(make_location(), b"#EXTM3U\n"))
    assert gateway.node(PHYSICAL + "/Playlists/Mix.m3u8").data == b"foreign"


def test_create_falls_back_to_exclusive_claim_when_hardlink_is_unavailable() -> None:
    gateway = make_gateway()
    gateway.hardlink_supported = False
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)
    publisher = adapter.playlist_publisher()
    target = make_location(f"{CONFIGURED}/New/Mix.m3u8")
    content = b"#EXTM3U\nnew\n"

    assert asyncio.run(publisher.supports_create(target)) is True
    asyncio.run(publisher.create(target, content))

    created = gateway.node(f"{PHYSICAL}/New/Mix.m3u8")
    assert created is not None and created.data == content
    assert any(
        command.startswith("mv -fT -- ") or command.startswith("mv --no-copy -fT -- ")
        for command in gateway.shell_calls
    )
    assert not any(".syncope-playlist-stage-" in path for path in gateway.nodes)
    assert not any(".syncope-probe-claim-" in path for path in gateway.nodes)


def test_create_is_unavailable_when_exclusive_claim_and_rename_fail() -> None:
    gateway = make_gateway()
    gateway.hardlink_supported = False
    gateway.rename_supported = False
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)
    publisher = adapter.playlist_publisher()
    target = make_location(f"{CONFIGURED}/New/Mix.m3u8")

    assert asyncio.run(publisher.supports_create(target)) is False
    with pytest.raises(PlaylistPublishRejected):
        asyncio.run(publisher.create(target, b"#EXTM3U\n"))
    assert gateway.node(f"{PHYSICAL}/New/Mix.m3u8") is None


def test_claim_create_never_replaces_an_occupied_target() -> None:
    gateway = make_gateway()
    gateway.hardlink_supported = False
    gateway.mkdirs(PHYSICAL + "/New")
    gateway.put_file(PHYSICAL + "/New/Mix.m3u8", b"foreign", mtime=1_700_000_000)
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)
    publisher = adapter.playlist_publisher()
    target = make_location(f"{CONFIGURED}/New/Mix.m3u8")

    with pytest.raises(PlaylistPublishRejected):
        asyncio.run(publisher.create(target, b"#EXTM3U\n"))
    assert gateway.node(PHYSICAL + "/New/Mix.m3u8").data == b"foreign"


def test_claim_create_cleans_a_partial_exclusive_claim() -> None:
    gateway = make_gateway()
    gateway.hardlink_supported = False
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)
    publisher = adapter.playlist_publisher()
    target = make_location(f"{CONFIGURED}/New/Mix.m3u8")
    assert asyncio.run(publisher.supports_create(target)) is True

    gateway.publish_failure_code = 2
    with pytest.raises(PlaylistPublishRejected):
        asyncio.run(publisher.create(target, b"#EXTM3U\n"))
    assert gateway.node(f"{PHYSICAL}/New/Mix.m3u8") is None


def test_claim_create_cancellation_after_claim_leaves_a_marker() -> None:
    gateway = make_gateway()
    gateway.hardlink_supported = False
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)
    publisher = adapter.playlist_publisher()
    target = make_location(f"{CONFIGURED}/New/Mix.m3u8")
    assert asyncio.run(publisher.supports_create(target)) is True

    def cancel() -> None:
        raise asyncio.CancelledError

    gateway.before_rename_hook = cancel
    with pytest.raises(PlaylistPublishUncertain):
        asyncio.run(publisher.create(target, b"#EXTM3U\n"))
    node = gateway.node(f"{PHYSICAL}/New/Mix.m3u8")
    assert node is not None and node.data.startswith(b"#SYNCOPE-CLAIM ")


def test_toybox_rename_fallback_preserves_inode_and_replaces_target() -> None:
    gateway = make_gateway()
    gateway.gnu_rename_supported = False
    original = b"#EXTM3U\nold\n"
    node = gateway.put_file(PHYSICAL + "/Playlists/Mix.m3u8", original, mtime=1_700_000_000)
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)
    publisher = adapter.playlist_publisher()
    output = b"#EXTM3U\nnew\n"

    assert asyncio.run(publisher.supports(make_location()))
    asyncio.run(publisher.replace(request(original, output, modified_at=datetime.fromtimestamp(node.mtime, UTC))))

    assert gateway.node(PHYSICAL + "/Playlists/Mix.m3u8").data == output
    assert any(command.startswith("mv -fT -- ") for command in gateway.shell_calls)


def test_unsupported_probe_keeps_the_original_and_reports_no_support() -> None:
    gateway = make_gateway()
    gateway.rename_supported = False
    original = b"#EXTM3U\nold\n"
    node = gateway.put_file(PHYSICAL + "/Playlists/Mix.m3u8", original, mtime=1_700_000_000)
    adapter = AndroidDevice(make_device(), serial="SERIAL", gateway=gateway)
    publisher = adapter.playlist_publisher()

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
    publisher = adapter.playlist_publisher()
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
    publisher = adapter.playlist_publisher()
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
    publisher = adapter.playlist_publisher()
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
    publisher = adapter.playlist_publisher()

    assert asyncio.run(publisher.supports(make_location(f"{CONFIGURED}/Playlists/Folder.m3u8"))) is False
    assert asyncio.run(publisher.supports(make_location(f"{CONFIGURED}/Playlists/Link.m3u8"))) is False
    assert not any(
        PurePosixPath(path).name == "payload" for path in gateway.nodes if ".syncope-playlist-stage-" in path
    )
