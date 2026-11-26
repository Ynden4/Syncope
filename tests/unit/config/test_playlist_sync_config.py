"""Strict duplicate settings for playlist synchronization."""

from copy import deepcopy
from typing import Any

import pytest
from pydantic import ValidationError

from syncope.config.models import AppConfig, PlaylistsConfig
from syncope.config.pairs import PlaylistPairsConfig, PlaylistPairSource
from unit.config.helpers import config_data


def playlist_pairs() -> dict[str, Any]:
    return {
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


def test_duplicates_default_to_off_when_absent() -> None:
    data = config_data()
    config = AppConfig.model_validate(data)
    assert config.playlists.duplicates == "off"
    assert PlaylistsConfig().duplicates == "off"


@pytest.mark.parametrize("mode", ["off", "report", "remove"])
def test_global_duplicate_mode_accepts_known_values(mode: str) -> None:
    data = config_data()
    data["playlists"] = {"duplicates": mode}
    config = AppConfig.model_validate(data)
    assert config.playlists.duplicates == mode


@pytest.mark.parametrize("value", [True, False, 1, "OFF", "Report", "unknown", None])
def test_global_duplicate_mode_rejects_non_literal_values(value: object) -> None:
    data = config_data()
    data["playlists"] = {"duplicates": value}
    with pytest.raises(ValidationError):
        AppConfig.model_validate(data)


def test_ref_duplicates_are_null_by_default() -> None:
    config = PlaylistPairsConfig.model_validate(playlist_pairs())
    assert config.pairs[0].refs["pc"].duplicates is None
    assert config.pairs[0].refs["phone"].duplicates is None


def test_ref_duplicates_accept_explicit_null() -> None:
    data = playlist_pairs()
    data["pairs"][0]["refs"]["pc"]["duplicates"] = None
    config = PlaylistPairsConfig.model_validate(data)
    assert config.pairs[0].refs["pc"].duplicates is None


@pytest.mark.parametrize("mode", ["off", "report", "remove"])
def test_ref_duplicates_override_global(mode: str) -> None:
    data = playlist_pairs()
    data["pairs"][0]["refs"]["pc"]["duplicates"] = mode
    config = PlaylistPairsConfig.model_validate(data)
    assert config.pairs[0].refs["pc"].duplicates == mode
    assert config.pairs[0].refs["phone"].duplicates is None


@pytest.mark.parametrize("value", [True, False, 0, "OFF", "none", ["off"]])
def test_ref_duplicates_reject_non_literal_values(value: object) -> None:
    data = playlist_pairs()
    data["pairs"][0]["refs"]["pc"]["duplicates"] = value
    with pytest.raises(ValidationError):
        PlaylistPairsConfig.model_validate(data)


def test_ref_duplicates_apply_to_master_and_manual_pairs() -> None:
    data = playlist_pairs()
    data["pairs"][0]["source"] = "manual"
    data["pairs"][0]["matched_by"] = "manual"
    data["pairs"][0]["confidence"] = None
    data["pairs"][0]["master"] = "phone"
    data["pairs"][0]["refs"]["phone"]["duplicates"] = "remove"
    config = PlaylistPairsConfig.model_validate(data)
    pair = config.pairs[0]
    assert pair.source is PlaylistPairSource.MANUAL
    assert pair.master == "phone"
    assert pair.refs["phone"].duplicates == "remove"


def test_existing_auto_pair_validation_is_unchanged() -> None:
    data = playlist_pairs()
    data["pairs"][0]["confidence"] = None
    with pytest.raises(ValidationError):
        PlaylistPairsConfig.model_validate(data)

    data = deepcopy(playlist_pairs())
    data["pairs"][0]["matched_by"] = "manual"
    with pytest.raises(ValidationError):
        PlaylistPairsConfig.model_validate(data)
