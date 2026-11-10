"""Loading, parsing and diagnostic behavior of the YAML loaders."""

import json
from pathlib import Path

import pytest

from syncope.config.errors import ConfigNotFoundError, ConfigReadError, ConfigValidationError
from syncope.config.loader import (
    default_config_path,
    default_directory_pairs_path,
    default_playlist_pairs_path,
    load_config,
    load_directory_pairs,
    load_playlist_pairs,
)
from unit.config.helpers import config_data, device, write_text


def _config_yaml() -> str:
    return """
schema_version: 1
devices:
  master: pc
  items:
    - id: pc
      kind: windows
      name: PC
"""


def test_load_minimal_config(tmp_path: Path) -> None:
    path = write_text(tmp_path / "config" / "config.yaml", _config_yaml())
    config = load_config(path)
    assert [device.id for device in config.devices.items] == ["pc"]


def test_missing_config_mentions_the_example(tmp_path: Path) -> None:
    with pytest.raises(ConfigNotFoundError, match=r"config\.example\.yaml"):
        load_config(tmp_path / "config" / "config.yaml")


def test_missing_directory_pairs_mentions_the_example(tmp_path: Path) -> None:
    with pytest.raises(ConfigNotFoundError, match=r"directory_pairs\.example\.yaml"):
        load_directory_pairs(tmp_path / "config" / "directory_pairs.yaml")


def test_missing_playlist_pairs_mentions_the_example(tmp_path: Path) -> None:
    with pytest.raises(ConfigNotFoundError, match=r"playlist_pairs\.example\.yaml"):
        load_playlist_pairs(tmp_path / "config" / "playlist_pairs.yaml")


def test_invalid_yaml_reports_position(tmp_path: Path) -> None:
    path = write_text(tmp_path / "config.yaml", "schema_version: [\n")
    with pytest.raises(ConfigReadError, match="line"):
        load_config(path)


def test_duplicate_keys_are_rejected(tmp_path: Path) -> None:
    path = write_text(tmp_path / "config.yaml", "schema_version: 1\nschema_version: 1\n")
    with pytest.raises(ConfigReadError):
        load_config(path)


def test_document_root_must_be_a_mapping(tmp_path: Path) -> None:
    path = write_text(tmp_path / "config.yaml", "- one\n- two\n")
    with pytest.raises(ConfigValidationError, match="root must be a mapping"):
        load_config(path)


def test_non_utf8_file_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ConfigReadError, match="UTF-8"):
        load_config(path)


def test_relative_path_uses_base_dir(tmp_path: Path) -> None:
    write_text(tmp_path / "config" / "config.yaml", _config_yaml())
    config = load_config("config/config.yaml", base_dir=tmp_path)
    assert [device.id for device in config.devices.items] == ["pc"]


def test_utf8_comments_and_quotes_are_preserved_on_load(tmp_path: Path) -> None:
    text = """
# Комментарий
schema_version: 1
devices:
  master: pc
  items:
    - id: pc
      kind: windows
      name: 'Компьютер'
"""
    path = write_text(tmp_path / "config" / "config.yaml", text)
    config = load_config(path)
    assert config.devices.items[0].name == "Компьютер"


def test_default_paths_honor_environment(tmp_path: Path) -> None:
    assert default_config_path({}, base_dir=tmp_path) == (tmp_path / "config" / "config.yaml").resolve()
    assert (
        default_directory_pairs_path({}, base_dir=tmp_path) == (tmp_path / "config" / "directory_pairs.yaml").resolve()
    )
    assert default_playlist_pairs_path({}, base_dir=tmp_path) == (tmp_path / "config" / "playlist_pairs.yaml").resolve()

    assert (
        default_config_path({"SYNCOPE_CONFIG": "custom.yaml"}, base_dir=tmp_path)
        == (tmp_path / "custom.yaml").resolve()
    )
    assert (
        default_directory_pairs_path({"SYNCOPE_DIRECTORY_PAIRS": str(tmp_path / "pairs.yaml")}, base_dir=tmp_path)
        == (tmp_path / "pairs.yaml").resolve()
    )
    assert (
        default_playlist_pairs_path({"SYNCOPE_PLAYLIST_PAIRS": "  "}, base_dir=tmp_path)
        == (tmp_path / "config" / "playlist_pairs.yaml").resolve()
    )


def test_invalid_model_values_are_reported_with_location(tmp_path: Path) -> None:
    data = config_data()
    device(data, "pc")["scan_workers"] = 0
    text = json.dumps(data)
    path = write_text(tmp_path / "config.yaml", text)
    with pytest.raises(ConfigValidationError) as error:
        load_config(path)
    assert "devices.items.0.windows.scan_workers" in str(error.value)
