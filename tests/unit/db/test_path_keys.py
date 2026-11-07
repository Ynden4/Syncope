"""Unit tests for platform-aware location keys."""

from pathlib import PurePosixPath

import pytest

from factories.devices import make_device_id
from syncope.db._paths import POSIX, WINDOWS, location_keys, location_keys_from_raw
from syncope.domain.paths.errors import InvalidPathError
from syncope.domain.paths.models import DeviceLocation


def test_windows_paths_are_case_and_separator_insensitive() -> None:
    first = location_keys_from_raw(r"C:\Music\Artist\A.mp3")
    second = location_keys_from_raw("c:/music/artist/a.mp3")

    assert first.platform == WINDOWS
    assert first.path_key == "c:/music/artist/a.mp3"
    assert first.path_key == second.path_key
    assert first.path_key_raw == "C:/Music/Artist/A.mp3"
    assert first.path_key_folded == "c:/music/artist/a.mp3"


def test_posix_paths_preserve_case() -> None:
    first = location_keys_from_raw("/storage/Music/A.mp3")
    second = location_keys_from_raw("/storage/music/a.mp3")

    assert first.platform == POSIX
    assert first.path_key == "/storage/Music/A.mp3"
    assert first.path_key != second.path_key
    assert first.path_key_folded == second.path_key_folded


def test_unc_path_is_windows() -> None:
    keys = location_keys_from_raw(r"\\Server\Share\Music\A.mp3")

    assert keys.platform == WINDOWS
    assert keys.path_key_raw == "//Server/Share/Music/A.mp3"
    assert keys.path_key == "//server/share/music/a.mp3"


def test_path_without_drive_is_posix() -> None:
    keys = location_keys_from_raw("/storage/emulated/0/Music/A.mp3")

    assert keys.platform == POSIX
    assert keys.path_key_raw == "/storage/emulated/0/Music/A.mp3"


def test_trailing_separators_do_not_change_keys() -> None:
    assert location_keys_from_raw("C:\\Music\\").path_key == location_keys_from_raw("C:\\Music").path_key
    assert location_keys_from_raw("/Music/").path_key == location_keys_from_raw("/Music").path_key


def test_roots_are_preserved() -> None:
    assert location_keys_from_raw("/").path_key == "/"
    assert location_keys_from_raw("C:\\").path_key == "c:/"


def test_location_keys_uses_raw_path() -> None:
    location = DeviceLocation(device_id=make_device_id("pc"), raw_path=r"C:\Music\A.mp3")

    keys = location_keys(location)

    assert keys.platform == WINDOWS
    assert keys.path_key == "c:/music/a.mp3"


def test_dots_are_collapsed() -> None:
    keys = location_keys_from_raw(r"C:\Music\.\Artist\A.mp3")

    assert keys.path_key == "c:/music/artist/a.mp3"


def test_relative_path_cannot_be_used_as_location_key() -> None:
    with pytest.raises(InvalidPathError):
        DeviceLocation(device_id=make_device_id(), raw_path=str(PurePosixPath("Music/A.mp3")))


def test_posix_backslash_is_a_literal_character() -> None:
    keys = location_keys_from_raw("/Music\\A.mp3")

    assert keys.platform == POSIX
    assert keys.path_key == "/Music\\A.mp3"
