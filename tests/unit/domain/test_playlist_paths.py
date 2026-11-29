"""Lexical playlist entry resolution tests (playlist ingestion slice)."""

from __future__ import annotations

import pytest

from factories.devices import make_android_device, make_root, make_windows_device
from factories.paths import make_location
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot, RootRole
from syncope.domain.playlists.errors import (
    InvalidPlaylistPathError,
    UnsupportedPlaylistReferenceError,
)
from syncope.domain.playlists.paths import resolve_playlist_entry, validate_playlist_location


def windows_device(*, excluded: tuple = ()):
    return make_windows_device(excluded=excluded)


def test_playlist_only_root_is_valid_for_playlist_but_not_for_entries() -> None:
    root = DeviceRoot(raw=r"C:\Music\Playlists", slot="playlists", roles=frozenset({RootRole.PLAYLISTS}))
    device = Device(device_id=DeviceId("pc"), kind=DeviceKind.WINDOWS, roots=(root,))

    validate_playlist_location(device, make_location("pc", r"C:\Music\Playlists\Mix.m3u8"))
    with pytest.raises(InvalidPlaylistPathError):
        resolve_playlist_entry(
            r"C:\Music\Playlists\one.flac",
            device=device,
            playlist_location=make_location("pc", r"C:\Music\Playlists\Mix.m3u8"),
        )


def test_playlist_may_reference_tracks_from_a_nested_tracks_root() -> None:
    parent = DeviceRoot(raw=r"C:\Music", slot="music", roles=frozenset({RootRole.TRACKS}))
    child = DeviceRoot(raw=r"C:\Music\Playlists", slot="playlists", roles=frozenset({RootRole.PLAYLISTS}))
    device = Device(
        device_id=DeviceId("pc"),
        kind=DeviceKind.WINDOWS,
        roots=(parent, child),
        target_root=parent,
    )

    location = resolve_playlist_entry(
        r"C:\Music\Album\one.flac",
        device=device,
        playlist_location=make_location("pc", r"C:\Music\Playlists\Mix.m3u8"),
    )
    assert location.raw_path == r"C:\Music\Album\one.flac"


def test_windows_relative_entry_resolves_from_playlist_directory() -> None:
    location = resolve_playlist_entry(
        "../Album/one.flac",
        device=windows_device(),
        playlist_location=make_location("pc", r"C:\Music\Lists\Mix.m3u8"),
    )
    assert location.raw_path == r"C:\Music\Album\one.flac"


def test_windows_parent_traversal_above_root_is_rejected() -> None:
    with pytest.raises(InvalidPlaylistPathError):
        resolve_playlist_entry(
            "../../other.flac",
            device=windows_device(),
            playlist_location=make_location("pc", r"C:\Music\Lists\Mix.m3u8"),
        )


def test_windows_dot_components_are_folded() -> None:
    location = resolve_playlist_entry(
        "./Album/./one.flac",
        device=windows_device(),
        playlist_location=make_location("pc", r"C:\Music\Lists\Mix.m3u8"),
    )
    assert location.raw_path == r"C:\Music\Lists\Album\one.flac"


def test_windows_absolute_entry_of_another_root_is_accepted() -> None:
    device = make_windows_device(roots=(make_root(r"C:\Music"), make_root(r"D:\Other", slot="other")))
    location = resolve_playlist_entry(
        r"D:\Other\one.flac",
        device=device,
        playlist_location=make_location("pc", r"C:\Music\Lists\Mix.m3u8"),
    )
    assert location.raw_path == r"D:\Other\one.flac"


def test_windows_absolute_entry_with_parent_traversal_is_rejected() -> None:
    with pytest.raises(InvalidPlaylistPathError):
        resolve_playlist_entry(
            r"C:\Music\..\Outside\one.flac",
            device=windows_device(),
            playlist_location=make_location("pc", r"C:\Music\Lists\Mix.m3u8"),
        )


@pytest.mark.parametrize(
    "raw",
    [
        "http://example.com/song.mp3",
        "file:///C:/Music/song.mp3",
        r"\\server\share\song.mp3",
        "//server/share/song.mp3",
    ],
)
def test_network_and_uri_references_are_unsupported(raw: str) -> None:
    with pytest.raises(UnsupportedPlaylistReferenceError):
        resolve_playlist_entry(
            raw,
            device=windows_device(),
            playlist_location=make_location("pc", r"C:\Music\Lists\Mix.m3u8"),
        )


@pytest.mark.parametrize(
    "raw",
    [
        r"C:mix.mp3",
        r"\mix.mp3",
        "/mix.mp3",
        r"\\?\C:\Music\mix.mp3",
        r"C:\Music\CON",
        r"C:\Music\bad:name.mp3",
    ],
)
def test_invalid_windows_paths_are_rejected(raw: str) -> None:
    with pytest.raises(InvalidPlaylistPathError):
        resolve_playlist_entry(
            raw,
            device=windows_device(),
            playlist_location=make_location("pc", r"C:\Music\Lists\Mix.m3u8"),
        )


def test_excluded_and_root_directories_are_rejected() -> None:
    device = windows_device(excluded=(make_root(r"C:\Music\Private"),))
    with pytest.raises(InvalidPlaylistPathError):
        resolve_playlist_entry(
            "../Private/one.flac",
            device=device,
            playlist_location=make_location("pc", r"C:\Music\Lists\Mix.m3u8"),
        )
    with pytest.raises(InvalidPlaylistPathError):
        resolve_playlist_entry(
            "..",
            device=windows_device(),
            playlist_location=make_location("pc", r"C:\Music\Lists\Mix.m3u8"),
        )


def test_android_paths_are_case_sensitive() -> None:
    device = make_android_device()
    upper = resolve_playlist_entry(
        "/storage/emulated/0/Music/One.flac",
        device=device,
        playlist_location=make_location("phone", "/storage/emulated/0/Music/Mix.m3u8"),
    )
    lower = resolve_playlist_entry(
        "/storage/emulated/0/Music/one.flac",
        device=device,
        playlist_location=make_location("phone", "/storage/emulated/0/Music/Mix.m3u8"),
    )
    assert upper.raw_path != lower.raw_path


@pytest.mark.parametrize(
    "raw",
    [
        r"C:\Music\one.flac",
        r"\\server\share\one.flac",
        r"Music\one.flac",
        "file:/storage/emulated/0/Music/one.flac",
        "http://example.com/one.flac",
    ],
)
def test_android_rejects_ambiguous_and_foreign_references(raw: str) -> None:
    with pytest.raises((InvalidPlaylistPathError, UnsupportedPlaylistReferenceError)):
        resolve_playlist_entry(
            raw,
            device=make_android_device(),
            playlist_location=make_location("phone", "/storage/emulated/0/Music/Mix.m3u8"),
        )


def test_android_parent_traversal_above_root_is_rejected() -> None:
    with pytest.raises(InvalidPlaylistPathError):
        resolve_playlist_entry(
            "../../outside.flac",
            device=make_android_device(),
            playlist_location=make_location("phone", "/storage/emulated/0/Music/Mix.m3u8"),
        )


@pytest.mark.parametrize(
    "raw",
    [
        "/sdcard/Music/One.flac",
        "/storage/self/primary/Music/One.flac",
        "/mnt/sdcard/Music/One.flac",
        "/storage/emulated/legacy/Music/One.flac",
    ],
)
def test_android_storage_aliases_resolve_to_the_configured_storage(raw: str) -> None:
    location = resolve_playlist_entry(
        raw,
        device=make_android_device(),
        playlist_location=make_location("phone", "/storage/emulated/0/Music/Mix.m3u8"),
    )
    assert location.raw_path == "/storage/emulated/0/Music/One.flac"


def test_android_alias_is_not_applied_to_another_emulated_user() -> None:
    with pytest.raises(InvalidPlaylistPathError):
        resolve_playlist_entry(
            "/storage/emulated/10/Music/One.flac",
            device=make_android_device(),
            playlist_location=make_location("phone", "/storage/emulated/0/Music/Mix.m3u8"),
        )
