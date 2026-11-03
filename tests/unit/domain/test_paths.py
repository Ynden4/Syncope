"""Unit tests for path normalization between device layouts and the canonical library (ADR-0007)."""

import dataclasses
from pathlib import PurePosixPath, PureWindowsPath

import pytest

from factories.devices import (
    ANDROID_ROOT,
    WINDOWS_ROOT,
    make_android_device,
    make_root,
    make_windows_device,
)
from factories.paths import make_canonical, make_location
from syncope.domain.paths.errors import InvalidPathError
from syncope.domain.paths.models import CanonicalPath, RelativePath
from syncope.domain.paths.normalize import to_canonical, to_locations, to_target


class TestToCanonical:
    """`to_canonical` maps a raw device location onto (slot, relative path)."""

    def test_windows_location_inside_root(self) -> None:
        device = make_windows_device()
        location = make_location("pc", r"C:\Music\Artist\song.mp3")

        assert to_canonical(location, device) == CanonicalPath(
            slot="music",
            path=RelativePath(PureWindowsPath("Artist", "song.mp3")),
        )

    def test_location_of_another_device_is_ignored(self) -> None:
        device = make_windows_device()
        location = make_location("phone", r"C:\Music\Artist\song.mp3")

        assert to_canonical(location, device) is None

    def test_location_outside_all_roots_is_ignored(self) -> None:
        device = make_windows_device()
        location = make_location("pc", r"D:\Downloads\song.mp3")

        assert to_canonical(location, device) is None

    def test_longest_matching_root_wins(self) -> None:
        music = make_root(WINDOWS_ROOT, "music")
        live = make_root(r"C:\Music\Live", "live")
        device = make_windows_device(roots=(music, live), target_root=music)

        assert to_canonical(make_location("pc", r"C:\Music\Live\song.mp3"), device) == CanonicalPath(
            slot="live",
            path=RelativePath(PureWindowsPath("song.mp3")),
        )

    def test_windows_paths_are_case_insensitive(self) -> None:
        device = make_windows_device()

        assert to_canonical(make_location("pc", r"c:\music\Artist\song.mp3"), device) == CanonicalPath(
            slot="music",
            path=RelativePath(PureWindowsPath("Artist", "song.mp3")),
        )

    def test_android_location_inside_root(self) -> None:
        device = make_android_device()
        location = make_location("phone", f"{ANDROID_ROOT}/Artist/song.flac")

        assert to_canonical(location, device) == CanonicalPath(
            slot="music",
            path=RelativePath(PurePosixPath("Artist", "song.flac")),
        )

    def test_android_paths_are_case_sensitive(self) -> None:
        device = make_android_device()
        location = make_location("phone", "/storage/emulated/0/music/Artist/song.flac")

        assert to_canonical(location, device) is None

    def test_location_equal_to_root_has_empty_relative_path(self) -> None:
        device = make_windows_device()

        canonical = to_canonical(make_location("pc", WINDOWS_ROOT), device)

        assert canonical is not None
        assert canonical.slot == "music"
        assert canonical.path.value.parts == ()


class TestToLocations:
    """`to_locations` returns every device root of the canonical slot."""

    def test_single_root(self) -> None:
        device = make_windows_device()

        assert to_locations(make_canonical("music", "Artist/song.mp3"), device) == (
            make_location("pc", str(PureWindowsPath(WINDOWS_ROOT, "Artist", "song.mp3"))),
        )

    def test_several_roots_of_one_slot_mirror_the_file(self) -> None:
        music = make_root(WINDOWS_ROOT, "music")
        mirror = make_root(r"C:\Backup\Music", "music")
        device = make_windows_device(roots=(music, mirror), target_root=music)

        locations = to_locations(make_canonical("music", "Artist/song.mp3"), device)

        assert [location.raw_path for location in locations] == [
            str(PureWindowsPath(WINDOWS_ROOT, "Artist", "song.mp3")),
            str(PureWindowsPath(r"C:\Backup\Music", "Artist", "song.mp3")),
        ]

    def test_unknown_slot_has_no_locations(self) -> None:
        device = make_windows_device()

        assert to_locations(make_canonical("video", "clip.mp4"), device) == ()

    def test_android_locations_use_posix_separators(self) -> None:
        device = make_android_device()

        assert to_locations(make_canonical("music", "Artist/song.flac"), device) == (
            make_location("phone", f"{ANDROID_ROOT}/Artist/song.flac"),
        )


class TestNestedRootAmbiguity:
    """An outgoing join must not be redirected by a deeper root."""

    def test_nested_root_with_another_slot_makes_the_mirror_ambiguous(self) -> None:
        music = make_root(WINDOWS_ROOT, "music")
        live = make_root(r"C:\Music\Live", "live")
        device = make_windows_device(roots=(music, live), target_root=music)

        with pytest.raises(InvalidPathError):
            to_locations(make_canonical("music", "Live/song.mp3"), device)
        with pytest.raises(InvalidPathError):
            to_target(make_canonical("music", "Live/song.mp3"), device)

    def test_nested_root_of_the_same_slot_is_ambiguous(self) -> None:
        outer = make_root(WINDOWS_ROOT, "music")
        inner = make_root(r"C:\Music\Sub", "music")
        device = make_windows_device(roots=(outer, inner), target_root=outer)

        with pytest.raises(InvalidPathError):
            to_locations(make_canonical("music", "Sub/song.mp3"), device)

    def test_paths_outside_the_nested_root_still_resolve(self) -> None:
        outer = make_root(WINDOWS_ROOT, "music")
        inner = make_root(r"C:\Music\Sub", "music")
        device = make_windows_device(roots=(outer, inner), target_root=outer)

        assert to_locations(make_canonical("music", "Artist/song.mp3"), device) == (
            make_location("pc", str(PureWindowsPath(WINDOWS_ROOT, "Artist", "song.mp3"))),
            make_location("pc", str(PureWindowsPath(r"C:\Music\Sub", "Artist", "song.mp3"))),
        )

    def test_windows_case_and_separator_spelling_round_trip(self) -> None:
        device = make_windows_device()

        canonical = to_canonical(make_location("pc", r"c:/MUSIC/Artist/song.mp3"), device)

        assert canonical == make_canonical("music", "Artist/song.mp3")
        assert to_locations(canonical, device)[0].raw_path == str(PureWindowsPath(WINDOWS_ROOT, "Artist", "song.mp3"))


class TestToTarget:
    """`to_target` points at the device's designated main root only."""

    def test_target_root_of_matching_slot(self) -> None:
        device = make_windows_device()

        assert to_target(make_canonical("music", "Artist/song.mp3"), device) == make_location(
            "pc", str(PureWindowsPath(WINDOWS_ROOT, "Artist", "song.mp3"))
        )

    def test_slot_mismatch_has_no_target(self) -> None:
        device = make_windows_device()

        assert to_target(make_canonical("video", "clip.mp4"), device) is None

    def test_target_uses_the_designated_root_not_the_first_one(self) -> None:
        scanner = make_root(r"C:\Inbox", "music")
        target = make_root(WINDOWS_ROOT, "music")
        device = make_windows_device(roots=(scanner, target), target_root=target)

        assert to_target(make_canonical("music", "song.mp3"), device) == make_location(
            "pc", str(PureWindowsPath(WINDOWS_ROOT, "song.mp3"))
        )

    def test_android_target_root(self) -> None:
        device = make_android_device()

        assert to_target(make_canonical("music", "song.flac"), device) == make_location(
            "phone", f"{ANDROID_ROOT}/song.flac"
        )


class TestPathValueObjects:
    """Path value objects compare by content and are immutable."""

    def test_device_location_compares_by_device_and_raw_path(self) -> None:
        assert make_location("pc", "C:/Music/a.mp3") == make_location("pc", "C:/Music/a.mp3")
        assert make_location("pc", "C:/Music/a.mp3") != make_location("phone", "C:/Music/a.mp3")
        assert make_location("pc", "C:/Music/a.mp3") != make_location("pc", "C:/Music/b.mp3")

    def test_device_location_is_hashable(self) -> None:
        assert {make_location("pc", "C:/Music/a.mp3"), make_location("pc", "C:/Music/a.mp3")} == {
            make_location("pc", "C:/Music/a.mp3")
        }

    def test_device_location_is_frozen(self) -> None:
        location = make_location()

        with pytest.raises(dataclasses.FrozenInstanceError):
            location.raw_path = "C:/Music/b.mp3"

    def test_relative_path_normalizes_the_pure_path_flavour(self) -> None:
        posix = RelativePath(PurePosixPath("Artist/song.mp3"))

        assert posix.value == PurePosixPath("Artist", "song.mp3")
        assert posix == RelativePath(PureWindowsPath("Artist/song.mp3"))

    def test_canonical_path_compares_slot_and_relative_path(self) -> None:
        assert make_canonical("music", "song.mp3") == make_canonical("music", "song.mp3")
        assert make_canonical("music", "song.mp3") != make_canonical("live", "song.mp3")
        assert make_canonical("music", "song.mp3") != make_canonical("music", "other.mp3")

    def test_canonical_path_is_frozen(self) -> None:
        canonical = make_canonical()

        with pytest.raises(dataclasses.FrozenInstanceError):
            canonical.slot = "live"


class TestExcludedRoots:
    """Exclusion is a scanning concern and does not affect path resolution."""

    def test_excluded_root_still_resolves_to_canonical(self) -> None:
        inbox = make_root(r"C:\Inbox", "music")
        excluded = make_root(r"C:\Music\Temp", "music")
        device = make_windows_device(roots=(inbox, excluded), target_root=inbox, excluded=(excluded,))

        assert to_canonical(make_location("pc", r"C:\Music\Temp\song.mp3"), device) == CanonicalPath(
            slot="music",
            path=RelativePath(PureWindowsPath("song.mp3")),
        )
