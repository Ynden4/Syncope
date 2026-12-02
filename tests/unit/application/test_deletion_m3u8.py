"""Byte-preserving M3U8 purge tests."""

from __future__ import annotations

import hashlib

import pytest

from factories.devices import make_android_device, make_root, make_windows_device
from factories.paths import make_location
from syncope.application.deletion.m3u8 import contains_unresolvable_lines, purge_m3u8
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.playlists.errors import (
    InvalidPlaylistEncodingError,
    InvalidPlaylistPathError,
    UnsupportedHlsPlaylistError,
    UnsupportedPlaylistReferenceError,
)
from syncope.domain.playlists.render import UnsupportedPlaylistMetadataError


def _windows() -> tuple[object, DeviceLocation]:
    device = make_windows_device(roots=(make_root(r"C:\Music", "music"),))
    return device, make_location("pc", r"C:\Music\Mix\mix.m3u8")


def _keys(*locations: DeviceLocation) -> frozenset[str]:
    return frozenset(location_keys(item).path_key for item in locations)


def test_windows_case_and_separators_are_matched() -> None:
    device, playlist = _windows()
    data = b"#EXTM3U\n#EXTINF:1,A\nc:/music/Artist/SONG.mp3\n#EXTINF:2,B\nC:\\Music\\Other\\b.mp3\n"
    output, removed = purge_m3u8(
        data,
        device=device,
        playlist=playlist,
        targets=_keys(make_location("pc", r"C:\Music\Artist\song.mp3")),
        unsupported="block",
    )
    assert removed == (3,)
    assert output == b"#EXTM3U\n#EXTINF:2,B\nC:\\Music\\Other\\b.mp3\n"


def test_android_storage_alias_is_matched() -> None:
    device = make_android_device(roots=(make_root("/storage/emulated/0/Music", "music"),))
    playlist = make_location("phone", "/storage/emulated/0/Music/Mix/mix.m3u8")
    output, removed = purge_m3u8(
        b"#EXTM3U\n/sdcard/Music/Artist/song.mp3\n",
        device=device,
        playlist=playlist,
        targets=_keys(make_location("phone", "/storage/emulated/0/Music/Artist/song.mp3")),
        unsupported="block",
    )
    assert removed == (2,)
    assert output == b"#EXTM3U\n"


def test_same_basename_on_another_path_is_kept() -> None:
    device, playlist = _windows()
    data = b"#EXTM3U\nC:\\Music\\Other\\song.mp3\nC:\\Music\\Artist\\song.mp3\n"
    output, removed = purge_m3u8(
        data,
        device=device,
        playlist=playlist,
        targets=_keys(make_location("pc", r"C:\Music\Artist\song.mp3")),
        unsupported="block",
    )
    assert removed == (3,)
    assert output == b"#EXTM3U\nC:\\Music\\Other\\song.mp3\n"


def test_repeated_entries_and_relative_references_are_removed() -> None:
    device, playlist = _windows()
    data = (
        b"#EXTM3U\n#EXTINF:1,A\n../Artist/song.mp3\n#EXTINF:2,A\n\n\n../Artist/song.mp3\n"
        b"#EXTINF:3,B\n../Artist/other.mp3\n"
    )
    output, removed = purge_m3u8(
        data,
        device=device,
        playlist=playlist,
        targets=_keys(make_location("pc", r"C:\Music\Artist\song.mp3")),
        unsupported="block",
    )
    assert removed == (3, 7)
    assert output == b"#EXTM3U\n\n\n#EXTINF:3,B\n../Artist/other.mp3\n"


def test_bom_crlf_and_no_final_lf_are_preserved() -> None:
    device, playlist = _windows()
    data = b"\xef\xbb\xbf#EXTM3U\r\n#EXTINF:1,A\r\n../Artist/song.mp3\r\n../Artist/other.mp3"
    output, removed = purge_m3u8(
        data,
        device=device,
        playlist=playlist,
        targets=_keys(make_location("pc", r"C:\Music\Artist\song.mp3")),
        unsupported="block",
    )
    assert removed == (3,)
    assert output == b"\xef\xbb\xbf#EXTM3U\r\n../Artist/other.mp3"


def test_unrelated_bytes_are_preserved_exactly() -> None:
    device, playlist = _windows()
    data = b"#EXTM3U\n#EXTINF:1,A\n../Artist/song.mp3\n#EXTINF:2,B\n../Artist/b.mp3\n"
    output, removed = purge_m3u8(
        data,
        device=device,
        playlist=playlist,
        targets=_keys(make_location("pc", r"C:\Music\Artist\song.mp3")),
        unsupported="block",
    )
    assert removed == (3,)
    expected = b"#EXTM3U\n#EXTINF:2,B\n../Artist/b.mp3\n"
    assert output == expected
    assert hashlib.sha256(output or b"").digest() == hashlib.sha256(expected).digest()


def test_all_entries_removed_returns_header() -> None:
    device, playlist = _windows()
    output, removed = purge_m3u8(
        b"#EXTM3U\n../Artist/song.mp3\n",
        device=device,
        playlist=playlist,
        targets=_keys(make_location("pc", r"C:\Music\Artist\song.mp3")),
        unsupported="block",
    )
    assert removed == (2,)
    assert output == b"#EXTM3U\n"


def test_no_match_returns_none() -> None:
    device, playlist = _windows()
    assert purge_m3u8(
        b"#EXTM3U\n../Artist/other.mp3\n",
        device=device,
        playlist=playlist,
        targets=_keys(make_location("pc", r"C:\Music\Artist\song.mp3")),
        unsupported="block",
    ) == (None, ())


@pytest.mark.parametrize(
    "data,error",
    [
        (b"#EXT-X-VERSION:3\n", UnsupportedHlsPlaylistError),
        (b"\xff\xfe", InvalidPlaylistEncodingError),
        (b"#EXTM3U\nhttps://example.test/song.mp3\n", UnsupportedPlaylistReferenceError),
        (b"#EXTM3U\nC:\\Outside\\song.mp3\n", InvalidPlaylistPathError),
        (b"#EXTM3U\n#UNKNOWN:1\n../Artist/song.mp3\n", UnsupportedPlaylistMetadataError),
    ],
)
def test_block_mode_rejects_unsupported_input(data: bytes, error: type[Exception]) -> None:
    device, playlist = _windows()
    with pytest.raises(error):
        purge_m3u8(
            data,
            device=device,
            playlist=playlist,
            targets=_keys(make_location("pc", r"C:\Music\Artist\song.mp3")),
            unsupported="block",
        )


def test_preserve_mode_keeps_unsupported_lines_and_comments() -> None:
    device, playlist = _windows()
    data = (
        b"#EXTM3U\n# a comment\nhttps://example.test/stream\n#EXT-X-VERSION:3\n"
        b"#EXTINF:1,A\n../Artist/song.mp3\n#EXTINF:2,B\nC:\\Outside\\b.mp3\n"
    )
    output, removed = purge_m3u8(
        data,
        device=device,
        playlist=playlist,
        targets=_keys(make_location("pc", r"C:\Music\Artist\song.mp3")),
        unsupported="preserve",
    )
    assert removed == (6,)
    assert output == (
        b"#EXTM3U\n# a comment\nhttps://example.test/stream\n#EXT-X-VERSION:3\n#EXTINF:2,B\nC:\\Outside\\b.mp3\n"
    )
    assert contains_unresolvable_lines(data, device=device, playlist=playlist)


def test_block_mode_rejects_external_path_even_without_target_match() -> None:
    device, playlist = _windows()
    data = b"#EXTM3U\nC:\\Outside\\song.mp3\n"
    with pytest.raises(InvalidPlaylistPathError):
        purge_m3u8(
            data,
            device=device,
            playlist=playlist,
            targets=_keys(make_location("pc", r"C:\Music\Artist\other.mp3")),
            unsupported="block",
        )
