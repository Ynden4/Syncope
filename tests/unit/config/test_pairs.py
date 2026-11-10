"""Schema invariants of the standalone pair files."""

from copy import deepcopy
from typing import Any

import pytest
from pydantic import ValidationError

from syncope.config.pairs import (
    DirectoryPairsConfig,
    PlaylistPairsConfig,
    PlaylistPairSource,
)

DIRECTORY_PAIRS: dict[str, Any] = {
    "schema_version": 1,
    "targets": {
        "pc": "C:\\Music",
        "phone": "/storage/emulated/0/Music",
    },
    "pairs": [
        {
            "id": "music",
            "slot": "music",
            "paths": {
                "pc": "C:\\Music",
                "phone": "/storage/emulated/0/Music",
            },
            "excluded": {
                "pc": ["C:\\Music\\Temp"],
                "phone": ["/storage/emulated/0/Music/Temp"],
            },
        },
        {
            "id": "playlists",
            "slot": "playlists",
            "paths": {
                "pc": "C:\\Music\\Playlists",
                "phone": "/storage/emulated/0/Music/Playlists",
            },
            "excluded": {"pc": [], "phone": []},
        },
    ],
}

PLAYLIST_PAIRS: dict[str, Any] = {
    "schema_version": 1,
    "pairs": [
        {
            "id": "road-trip",
            "name": "Road Trip",
            "source": "auto",
            "confidence": 0.97,
            "matched_by": "name",
            "master": None,
            "enabled": True,
            "refs": {
                "pc": {
                    "playlist_id": None,
                    "path": "C:\\Music\\Playlists\\Road Trip.m3u8",
                    "name": "Road Trip",
                },
                "phone": {
                    "playlist_id": None,
                    "path": "/storage/emulated/0/Music/Playlists/Road Trip.m3u8",
                    "name": "Road Trip",
                },
            },
        }
    ],
}


def directory_pairs() -> dict[str, Any]:
    return deepcopy(DIRECTORY_PAIRS)


def playlist_pairs() -> dict[str, Any]:
    return deepcopy(PLAYLIST_PAIRS)


def test_directory_pairs_example_is_valid() -> None:
    config = DirectoryPairsConfig.model_validate(directory_pairs())
    assert [pair.id for pair in config.pairs] == ["music", "playlists"]
    assert config.targets.root["pc"] == "C:\\Music"
    assert config.pairs[0].paths["phone"] == "/storage/emulated/0/Music"
    assert config.pairs[0].excluded.root["pc"] == ("C:\\Music\\Temp",)


def test_directory_pairs_support_any_number_of_devices() -> None:
    data = directory_pairs()
    data["targets"]["laptop"] = "D:\\Music"
    data["pairs"][0]["paths"]["laptop"] = "D:\\Music"
    data["pairs"][0]["excluded"]["laptop"] = ["D:\\Music\\Temp"]
    config = DirectoryPairsConfig.model_validate(data)
    assert set(config.pairs[0].paths) == {"pc", "phone", "laptop"}


def test_directory_pairs_require_at_least_one_pair() -> None:
    data = directory_pairs()
    data["pairs"] = []
    with pytest.raises(ValidationError):
        DirectoryPairsConfig.model_validate(data)


def test_directory_pair_requires_a_path() -> None:
    data = directory_pairs()
    data["pairs"][0]["paths"] = {}
    with pytest.raises(ValidationError):
        DirectoryPairsConfig.model_validate(data)


def test_directory_pair_ids_are_unique() -> None:
    data = directory_pairs()
    data["pairs"][1]["id"] = "music"
    with pytest.raises(ValidationError):
        DirectoryPairsConfig.model_validate(data)


def test_directory_roots_are_unique_per_device() -> None:
    data = directory_pairs()
    data["pairs"][1]["paths"]["pc"] = "c:\\music"  # equivalent on Windows
    with pytest.raises(ValidationError):
        DirectoryPairsConfig.model_validate(data)


def test_excluded_path_must_be_inside_a_root_of_the_same_device() -> None:
    data = directory_pairs()
    data["pairs"][0]["excluded"]["pc"] = ["C:\\Other\\Temp"]
    with pytest.raises(ValidationError):
        DirectoryPairsConfig.model_validate(data)


def test_target_must_be_one_of_the_device_roots() -> None:
    data = directory_pairs()
    data["targets"]["pc"] = "C:\\Other"
    with pytest.raises(ValidationError):
        DirectoryPairsConfig.model_validate(data)


def test_target_must_not_be_inside_excluded() -> None:
    data = directory_pairs()
    data["pairs"][0]["excluded"]["pc"] = ["C:\\Music"]
    with pytest.raises(ValidationError):
        DirectoryPairsConfig.model_validate(data)


def test_one_sided_pair_and_mirror_slots_are_allowed() -> None:
    data = directory_pairs()
    data["pairs"] = [
        {"id": "inbox", "slot": "music", "paths": {"pc": "C:\\Inbox"}},
        {"id": "mirror", "slot": "music", "paths": {"pc": "C:\\Music\\Mirror"}},
    ]
    data["targets"] = {"pc": "C:\\Inbox"}
    config = DirectoryPairsConfig.model_validate(data)
    assert set(config.pairs[0].paths) == {"pc"}
    assert {pair.slot for pair in config.pairs} == {"music"}


def test_targets_may_be_empty_for_a_fully_disabled_setup() -> None:
    data = directory_pairs()
    data["targets"] = {}
    config = DirectoryPairsConfig.model_validate(data)
    assert config.targets.root == {}


def test_relative_directory_paths_are_rejected() -> None:
    data = directory_pairs()
    data["pairs"][0]["paths"]["pc"] = "Music"
    with pytest.raises(ValidationError):
        DirectoryPairsConfig.model_validate(data)


def test_playlist_pairs_example_is_valid() -> None:
    config = PlaylistPairsConfig.model_validate(playlist_pairs())
    pair = config.pairs[0]
    assert pair.source is PlaylistPairSource.AUTO
    assert pair.master is None
    assert pair.confidence == pytest.approx(0.97)
    assert set(pair.refs) == {"pc", "phone"}


def test_playlist_pairs_support_any_number_of_devices() -> None:
    data = playlist_pairs()
    data["pairs"][0]["refs"]["laptop"] = {
        "playlist_id": None,
        "path": "D:\\Music\\Playlists\\Road Trip.m3u8",
        "name": "Road Trip",
    }
    config = PlaylistPairsConfig.model_validate(data)
    assert set(config.pairs[0].refs) == {"pc", "phone", "laptop"}


def test_playlist_pairs_may_be_empty() -> None:
    config = PlaylistPairsConfig.model_validate({"schema_version": 1, "pairs": []})
    assert config.pairs == ()


def test_playlist_pair_requires_a_reference() -> None:
    data = playlist_pairs()
    data["pairs"][0]["refs"] = {}
    with pytest.raises(ValidationError):
        PlaylistPairsConfig.model_validate(data)


def test_playlist_pair_ids_are_unique() -> None:
    data = playlist_pairs()
    data["pairs"].append(deepcopy(data["pairs"][0]))
    data["pairs"][1]["refs"]["pc"]["path"] = "C:\\Music\\Playlists\\Other.m3u8"
    data["pairs"][1]["refs"]["phone"]["path"] = "/storage/emulated/0/Music/Playlists/Other.m3u8"
    with pytest.raises(ValidationError):
        PlaylistPairsConfig.model_validate(data)


def test_playlist_paths_are_unique_per_device() -> None:
    data = playlist_pairs()
    duplicate = deepcopy(data["pairs"][0])
    duplicate["id"] = "other"
    data["pairs"].append(duplicate)
    with pytest.raises(ValidationError):
        PlaylistPairsConfig.model_validate(data)


def test_manual_pair_requires_manual_match_and_no_confidence() -> None:
    data = playlist_pairs()
    data["pairs"][0]["source"] = "manual"
    with pytest.raises(ValidationError):
        PlaylistPairsConfig.model_validate(data)

    data["pairs"][0]["matched_by"] = "manual"
    data["pairs"][0]["confidence"] = 0.5
    with pytest.raises(ValidationError):
        PlaylistPairsConfig.model_validate(data)

    data["pairs"][0]["confidence"] = None
    config = PlaylistPairsConfig.model_validate(data)
    assert config.pairs[0].source is PlaylistPairSource.MANUAL


def test_auto_pair_requires_confidence_and_non_manual_match() -> None:
    data = playlist_pairs()
    data["pairs"][0]["confidence"] = None
    with pytest.raises(ValidationError):
        PlaylistPairsConfig.model_validate(data)

    data = playlist_pairs()
    data["pairs"][0]["matched_by"] = "manual"
    with pytest.raises(ValidationError):
        PlaylistPairsConfig.model_validate(data)


def test_master_must_be_one_of_the_referenced_devices() -> None:
    data = playlist_pairs()
    data["pairs"][0]["master"] = "tablet"
    with pytest.raises(ValidationError):
        PlaylistPairsConfig.model_validate(data)

    data["pairs"][0]["master"] = "phone"
    config = PlaylistPairsConfig.model_validate(data)
    assert config.pairs[0].master == "phone"


def test_playlist_paths_must_be_absolute() -> None:
    data = playlist_pairs()
    data["pairs"][0]["refs"]["pc"]["path"] = "Playlists\\Road Trip.m3u8"
    with pytest.raises(ValidationError):
        PlaylistPairsConfig.model_validate(data)


def test_playlist_id_may_be_null_or_a_string() -> None:
    data = playlist_pairs()
    data["pairs"][0]["refs"]["pc"]["playlist_id"] = "abc"
    config = PlaylistPairsConfig.model_validate(data)
    assert config.pairs[0].refs["pc"].playlist_id == "abc"


def test_pair_schema_version_is_required() -> None:
    with pytest.raises(ValidationError):
        PlaylistPairsConfig.model_validate({"pairs": []})
