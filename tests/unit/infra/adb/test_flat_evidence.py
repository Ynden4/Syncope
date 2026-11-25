"""Flat proof: bounded recursive listings, unicode names and explicit coverage."""

from __future__ import annotations

import asyncio
import shlex
import stat
from pathlib import PurePosixPath

from factories.devices import make_android_device
from syncope.infra.adb._client import RemoteStat, ShellResult
from syncope.infra.adb._flat_evidence import FlatProofLimits, take_flat_proof
from syncope.infra.adb.errors import AdbAccessError, AdbProtocolError


def _dir(mode: int = 0o755, *, dev: int = 1, ino: int = 1, mtime: int = 100) -> RemoteStat:
    return RemoteStat(stat.S_IFDIR | mode, 0, mtime, dev, ino)


def _file(size: int, *, mtime: int = 100) -> RemoteStat:
    return RemoteStat(stat.S_IFREG | 0o644, size, mtime, 1, size)


class _Gateway:
    def __init__(self, stats: dict[str, RemoteStat], listings: dict[str, bytes]) -> None:
        self.stats = stats
        self.listings = listings
        self.failures: dict[str, Exception] = {}
        self.bounded_calls: list[str] = []

    async def stat(self, path: str) -> RemoteStat | None:
        return self.stats.get(path)

    async def shell_bounded(self, command: str, *, timeout: float, max_bytes: int) -> ShellResult:
        self.bounded_calls.append(command)
        directory = shlex.split(command)[1]
        failure = self.failures.get(directory)
        if failure is not None:
            raise failure
        return ShellResult(self.listings.get(directory, b""), 0)


class _PathMap:
    def __init__(self, mapping: dict[str, PurePosixPath | None]) -> None:
        self.mapping = mapping

    async def ensure(self, gateway: _Gateway, *, require_all: bool = False) -> dict[str, PurePosixPath | None]:
        return dict(self.mapping)

    def configured(self, physical: PurePosixPath, mapping: dict[str, PurePosixPath | None]) -> PurePosixPath | None:
        for raw, physical_root in mapping.items():
            if physical_root is not None and physical.is_relative_to(physical_root):
                return PurePosixPath(raw).joinpath(*physical.relative_to(physical_root).parts)
        return None


def _device_and_map():
    device = make_android_device()
    physical_root = PurePosixPath("/sdcard/Music")
    path_map = _PathMap({"/storage/emulated/0/Music": physical_root})
    return device, physical_root, path_map


def test_flat_proof_walks_nested_unicode_names_and_flags_control_characters() -> None:
    device, physical_root, path_map = _device_and_map()
    unicode_name = "unicode song.mp3"
    gateway = _Gateway(
        {
            str(physical_root): _dir(),
            str(physical_root / "Artist"): _dir(ino=2),
            str(physical_root / "Artist" / "deep.mp3"): _file(10),
            str(physical_root / "plain.mp3"): _file(20),
            str(physical_root / unicode_name): _file(30),
            str(physical_root / "line\nname.mp3"): _file(40),
        },
        {
            str(physical_root): (
                b"/sdcard/Music/Artist\x00/sdcard/Music/plain.mp3\x00"
                + f"/sdcard/Music/{unicode_name}".encode()
                + b"\x00/sdcard/Music/line\nname.mp3\x00"
            ),
            str(physical_root / "Artist"): b"/sdcard/Music/Artist/deep.mp3\x00",
        },
    )

    result = asyncio.run(take_flat_proof(gateway, device, path_map, device.roots))

    assert not result.snapshot.complete
    assert [issue.kind.value for issue in result.issues] == ["unsupported_object"]
    assert [entry.location.raw_path for entry in result.snapshot.entries] == [
        "/storage/emulated/0/Music/Artist/deep.mp3",
        "/storage/emulated/0/Music/plain.mp3",
        f"/storage/emulated/0/Music/{unicode_name}",
    ]
    assert not hasattr(gateway, "listdir")


def test_flat_proof_marks_unsupported_or_truncated_listing_incomplete() -> None:
    device, physical_root, path_map = _device_and_map()
    gateway = _Gateway({str(physical_root): _dir()}, {})
    gateway.failures[str(physical_root)] = AdbProtocolError("missing status")

    result = asyncio.run(take_flat_proof(gateway, device, path_map, device.roots))

    assert not result.snapshot.complete
    assert result.issues
    assert result.snapshot.entries == ()


def test_flat_proof_marks_missing_child_and_symlink_incomplete() -> None:
    device, physical_root, path_map = _device_and_map()
    gateway = _Gateway(
        {
            str(physical_root): _dir(),
            str(physical_root / "link.mp3"): RemoteStat(stat.S_IFLNK | 0o777, 0, 100, 1, 0),
        },
        {str(physical_root): b"/sdcard/Music/link.mp3\x00/sdcard/Music/gone.mp3\x00"},
    )

    result = asyncio.run(take_flat_proof(gateway, device, path_map, device.roots))

    assert not result.snapshot.complete
    assert {issue.kind.value for issue in result.issues} == {"unsafe_object", "not_found"}


def test_flat_proof_directory_identity_change_is_incomplete() -> None:
    device, physical_root, path_map = _device_and_map()

    class ChangingGateway(_Gateway):
        calls = 0

        async def stat(self, path: str) -> RemoteStat | None:
            if path == str(physical_root):
                self.calls += 1
                return _dir(mtime=100 if self.calls == 1 else 200)
            return await super().stat(path)

    gateway = ChangingGateway({str(physical_root): _dir()}, {str(physical_root): b""})

    result = asyncio.run(take_flat_proof(gateway, device, path_map, device.roots))

    assert not result.snapshot.complete
    assert result.issues[0].kind.value == "unsafe_object"


def test_flat_proof_budgets_and_access_errors_are_explicit() -> None:
    device, physical_root, path_map = _device_and_map()
    gateway = _Gateway(
        {str(physical_root): _dir(), str(physical_root / "private"): _dir(ino=2)},
        {str(physical_root): b"/sdcard/Music/private\x00"},
    )
    gateway.failures[str(physical_root / "private")] = AdbAccessError("denied")

    result = asyncio.run(
        take_flat_proof(
            gateway,
            device,
            path_map,
            device.roots,
            limits=FlatProofLimits(max_directories=1, max_children=1),
        )
    )

    assert not result.snapshot.complete
    assert result.issues
