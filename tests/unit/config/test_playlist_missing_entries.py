"""Missing playlist-entry and playlist configuration defaults."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from syncope.config.models import (
    AppConfig,
    FullSyncConfig,
    MissingEntriesMode,
    MissingPlaylistsMode,
    PlaylistsConfig,
)


def _config(*, playlists: dict[str, object] | None = None, full_sync: dict[str, object] | None = None) -> AppConfig:
    payload: dict[str, object] = {
        "schema_version": 1,
        "devices": {
            "master": "pc",
            "items": [
                {"id": "pc", "kind": "windows", "name": "PC"},
                {"id": "phone", "kind": "android", "name": "Phone", "serial": "s"},
            ],
        },
    }
    if playlists is not None:
        payload["playlists"] = playlists
    if full_sync is not None:
        payload["full_sync"] = full_sync
    return AppConfig.model_validate(payload)


def test_missing_entry_defaults_keep_current_behavior() -> None:
    config = _config()
    assert config.playlists.missing_entries is MissingEntriesMode.OFF
    assert config.full_sync.missing_entries is MissingEntriesMode.OFF
    assert config.full_sync.missing_playlists is MissingPlaylistsMode.KEEP
    assert PlaylistsConfig().missing_entries is MissingEntriesMode.OFF
    assert FullSyncConfig().missing_playlists is MissingPlaylistsMode.KEEP


@pytest.mark.parametrize("mode", ["off", "report", "remove"])
def test_playlist_missing_entries_accepts_documented_modes(mode: str) -> None:
    config = _config(playlists={"missing_entries": mode}, full_sync={"missing_entries": mode})
    assert config.playlists.missing_entries.value == mode
    assert config.full_sync.missing_entries.value == mode


@pytest.mark.parametrize("mode", ["keep", "report", "delete"])
def test_missing_playlists_accepts_documented_modes(mode: str) -> None:
    config = _config(full_sync={"missing_playlists": mode})
    assert config.full_sync.missing_playlists.value == mode


def test_missing_entries_rejects_unknown_mode() -> None:
    with pytest.raises(ValidationError):
        _config(playlists={"missing_entries": "delete"})
    with pytest.raises(ValidationError):
        _config(full_sync={"missing_entries": "keep"})


def test_missing_playlists_rejects_unknown_mode() -> None:
    with pytest.raises(ValidationError):
        _config(full_sync={"missing_playlists": "remove"})
