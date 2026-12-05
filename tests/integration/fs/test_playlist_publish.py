"""Real Windows checked-handle playlist replacement integration tests."""

from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from factories.devices import make_root, make_windows_device
from syncope.application.playlists.sync.models import PlaylistReplaceRequest
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.errors import PlaylistPublishRejected
from syncope.infra.fs.windows.playlist_publish import WindowsPlaylistPublisher

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows checked-handle publisher")


def precondition(path: Path) -> FilePrecondition:
    info = path.stat()
    return FilePrecondition(
        size=info.st_size,
        modified_at=datetime.fromtimestamp(info.st_mtime, UTC),
    )


def request(path: Path, original: bytes, output: bytes, *, location: Path | None = None) -> PlaylistReplaceRequest:
    return PlaylistReplaceRequest(
        location=DeviceLocation(DeviceId("pc"), str(location or path)),
        expected=precondition(path),
        original_sha256=hashlib.sha256(original).hexdigest(),
        output=output,
        output_sha256=hashlib.sha256(output).hexdigest(),
    )


def make_publisher(tmp_path: Path) -> WindowsPlaylistPublisher:
    return WindowsPlaylistPublisher(make_windows_device(roots=(make_root(str(tmp_path), "music"),)))


def test_create_publishes_absent_playlist_after_guarded_mkdir(tmp_path: Path) -> None:
    playlist = tmp_path / "Nested" / "Lists" / "Mix.m3u8"
    publisher = make_publisher(tmp_path)
    target = DeviceLocation(DeviceId("pc"), str(playlist))
    content = b"#EXTM3U\nC:\\Music\\A.flac\n"

    assert asyncio.run(publisher.supports_create(target))
    asyncio.run(publisher.create(target, content))

    assert playlist.read_bytes() == content
    assert not any(path.name.startswith(".syncope-playlist-") for path in playlist.parent.iterdir())


def test_create_never_replaces_an_occupied_target(tmp_path: Path) -> None:
    playlist = tmp_path / "Lists" / "Mix.m3u8"
    playlist.parent.mkdir()
    playlist.write_bytes(b"foreign")
    publisher = make_publisher(tmp_path)
    target = DeviceLocation(DeviceId("pc"), str(playlist))

    with pytest.raises(PlaylistPublishRejected):
        asyncio.run(publisher.create(target, b"#EXTM3U\n"))
    assert playlist.read_bytes() == b"foreign"
    assert not any(path.name.startswith(".syncope-playlist-") for path in playlist.parent.iterdir())


def test_checked_replace_keeps_original_until_one_verified_swap(tmp_path: Path) -> None:
    playlist = tmp_path / "Playlists" / "Mix.m3u8"
    playlist.parent.mkdir()
    original = b"#EXTM3U\nC:\\Music\\A.flac\n"
    playlist.write_bytes(original)
    output = b"#EXTM3U\nC:\\Music\\B.flac\n"
    publisher = make_publisher(tmp_path)

    assert asyncio.run(publisher.supports(DeviceLocation(DeviceId("pc"), str(playlist))))
    asyncio.run(publisher.replace(request(playlist, original, output)))

    assert playlist.read_bytes() == output
    assert not any(path.name.startswith(".syncope-playlist-") for path in playlist.parent.iterdir())


def test_stale_bytes_are_rejected_and_never_truncated(tmp_path: Path) -> None:
    playlist = tmp_path / "Mix.m3u8"
    original = b"#EXTM3U\nA\n"
    playlist.write_bytes(original)
    publisher = make_publisher(tmp_path)
    pending = request(playlist, original, b"#EXTM3U\nB\n")
    playlist.write_bytes(b"#EXTM3U\nchanged\n")

    with pytest.raises(PlaylistPublishRejected):
        asyncio.run(publisher.replace(pending))
    assert playlist.read_bytes() == b"#EXTM3U\nchanged\n"
    assert not any(path.name.startswith(".syncope-playlist-") for path in tmp_path.iterdir())


def test_same_size_byte_change_is_rejected_even_with_unchanged_mtime(tmp_path: Path) -> None:
    playlist = tmp_path / "Mix.m3u8"
    original = b"#EXTM3U\nA\n"
    playlist.write_bytes(original)
    publisher = make_publisher(tmp_path)
    original_stat = playlist.stat()
    pending = request(playlist, original, b"#EXTM3U\nB\n")
    changed = b"#EXTM3U\nC\n"
    assert len(changed) == len(original)
    playlist.write_bytes(changed)
    os.utime(playlist, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    with pytest.raises(PlaylistPublishRejected):
        asyncio.run(publisher.replace(pending))
    assert playlist.read_bytes() == changed


def test_repeated_checked_replacement_is_valid(tmp_path: Path) -> None:
    playlist = tmp_path / "Mix.m3u8"
    first = b"#EXTM3U\nA\n"
    playlist.write_bytes(first)
    publisher = make_publisher(tmp_path)
    second = b"#EXTM3U\nB\n"
    asyncio.run(publisher.replace(request(playlist, first, second)))
    third = b"#EXTM3U\nC\n"
    asyncio.run(publisher.replace(request(playlist, second, third)))
    assert playlist.read_bytes() == third


def test_non_m3u8_is_rejected_before_staging(tmp_path: Path) -> None:
    playlist = tmp_path / "Mix.m3u"
    playlist.write_bytes(b"#EXTM3U\nA\n")
    publisher = make_publisher(tmp_path)
    assert asyncio.run(publisher.supports(DeviceLocation(DeviceId("pc"), str(playlist)))) is False
    with pytest.raises(PlaylistPublishRejected):
        asyncio.run(publisher.replace(request(playlist, playlist.read_bytes(), b"#EXTM3U\nB\n")))
    assert playlist.read_bytes() == b"#EXTM3U\nA\n"


def test_directory_and_symlink_targets_are_not_supported(tmp_path: Path) -> None:
    directory = tmp_path / "Folder.m3u8"
    directory.mkdir()
    publisher = make_publisher(tmp_path)
    assert asyncio.run(publisher.supports(DeviceLocation(DeviceId("pc"), str(directory)))) is False

    target = tmp_path / "Target.m3u8"
    target.write_bytes(b"#EXTM3U\n")
    link = tmp_path / "Link.m3u8"
    try:
        os.symlink(target, link)
    except OSError:
        pytest.skip("symlink creation is unavailable")
    assert asyncio.run(publisher.supports(DeviceLocation(DeviceId("pc"), str(link)))) is False


def test_unc_and_outside_root_paths_are_not_supported(tmp_path: Path) -> None:
    publisher = make_publisher(tmp_path)
    assert asyncio.run(publisher.supports(DeviceLocation(DeviceId("pc"), r"\\server\share\Mix.m3u8"))) is False
    assert asyncio.run(publisher.supports(DeviceLocation(DeviceId("pc"), r"C:\Windows\Mix.m3u8"))) is False


def test_junction_target_is_not_supported(tmp_path: Path) -> None:
    target_dir = tmp_path / "TargetDir"
    target_dir.mkdir()
    junction = tmp_path / "Junction.m3u8"
    completed = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(target_dir)],
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        pytest.skip("junction creation is unavailable")
    publisher = make_publisher(tmp_path)
    pending = tmp_path / "Source.m3u8"
    pending.write_bytes(b"#EXTM3U\n")
    try:
        assert asyncio.run(publisher.supports(DeviceLocation(DeviceId("pc"), str(junction)))) is False
        with pytest.raises(PlaylistPublishRejected):
            asyncio.run(publisher.replace(request(pending, b"#EXTM3U\n", b"#EXTM3U\nB\n", location=junction)))
        assert pending.read_bytes() == b"#EXTM3U\n"
    finally:
        junction.rmdir()


def test_create_blocks_a_symlinked_parent(tmp_path: Path) -> None:
    real = tmp_path / "Real"
    real.mkdir()
    link = tmp_path / "Linked"
    try:
        os.symlink(real, link, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is unavailable")
    publisher = make_publisher(tmp_path)
    target = DeviceLocation(DeviceId("pc"), str(link / "Mix.m3u8"))

    with pytest.raises(PlaylistPublishRejected):
        asyncio.run(publisher.create(target, b"#EXTM3U\n"))
    assert not (real / "Mix.m3u8").exists()
