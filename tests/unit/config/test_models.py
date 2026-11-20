"""Schema invariants of the main `config.yaml` model."""

from typing import Any

import pytest
from pydantic import ValidationError

from syncope.config.models import (
    AppConfig,
    FastHashRuleConfig,
    LogLevel,
    MatchRuleConfig,
)
from syncope.domain.catalog.models import AndroidMetadataMode, TagMode
from syncope.domain.playlists.models import PlaylistFormat
from syncope.domain.sync.models import FileStructureMode
from syncope.domain.tracks.models import TrackFormat
from unit.config.helpers import add_device, config_data, device, set_path


def validate(data: dict[str, Any]) -> AppConfig:
    return AppConfig.model_validate(data)


def test_minimal_config_uses_defaults() -> None:
    config = validate(config_data())

    assert config.schema_version == 1
    assert config.paths.data == "data"
    assert config.database.url.startswith("sqlite+aiosqlite")
    assert config.logging.level is LogLevel.INFO
    assert config.logging.file == "data/logs/syncope.log"
    assert config.telegram.enabled is False
    assert config.telegram.allowed_user_ids == ()
    assert config.adb.port == 5037
    assert config.file_structure.mode is FileStructureMode.PRESERVE_TREE
    assert config.hashing.fast_hash_size_kb == 256
    assert config.hashing.full_hash_enabled is False
    assert [rule.id for rule in config.matching.rules] == ["tags", "filename", "fast_hash", "full_hash"]
    assert isinstance(config.matching.rules[2], FastHashRuleConfig)
    assert TrackFormat.MP3 in config.library.audio_extensions
    assert PlaylistFormat.M3U8 in config.library.playlist_extensions
    assert config.playlists.format is PlaylistFormat.M3U8


def test_multiple_devices_of_each_kind_are_allowed() -> None:
    data = config_data()
    add_device(data, {"id": "laptop", "kind": "windows", "name": "Laptop"})
    add_device(data, {"id": "phone", "kind": "android", "name": "Phone", "serial": "emulator-5554"})
    add_device(data, {"id": "tablet", "kind": "android", "name": "Tablet", "serial": "emulator-5556"})

    config = validate(data)

    assert [item.id for item in config.devices.items] == ["pc", "laptop", "phone", "tablet"]


def test_unknown_top_level_key_is_rejected(minimal_config: dict[str, Any]) -> None:
    minimal_config["unexpected"] = 1
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_unknown_nested_key_is_rejected(minimal_config: dict[str, Any]) -> None:
    device(minimal_config, "pc")["unexpected"] = 1
    with pytest.raises(ValidationError):
        validate(minimal_config)


@pytest.mark.parametrize("version", [2, "1", True, None])
def test_schema_version_must_be_integer_one(minimal_config: dict[str, Any], version: object) -> None:
    minimal_config["schema_version"] = version
    with pytest.raises(ValidationError):
        validate(minimal_config)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("scan_workers", "4"),
        ("scan_workers", True),
        ("progress_interval_seconds", "0.1"),
        ("progress_interval_seconds", False),
    ],
)
def test_device_numbers_and_booleans_are_strict(minimal_config: dict[str, Any], field: str, value: object) -> None:
    device(minimal_config, "pc")[field] = value
    with pytest.raises(ValidationError):
        validate(minimal_config)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("hashing", "fast_hash_size_kb"), "256"),
        (("hashing", "fast_hash_size_kb"), True),
        (("matching", "accept_score"), True),
        (("matching", "accept_score"), "0.5"),
        (("database", "regex_timeout_seconds"), True),
        (("telegram", "enabled"), 1),
    ],
)
def test_numbers_and_booleans_are_strict(minimal_config: dict[str, Any], path: tuple[str, ...], value: object) -> None:
    set_path(minimal_config, path, value)
    with pytest.raises(ValidationError):
        validate(minimal_config)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("database", "regex_timeout_seconds"), 0),
        (("database", "busy_timeout_seconds"), 0),
        (("adb", "port"), 0),
        (("adb", "port"), 65536),
        (("adb", "max_connections"), 0),
        (("hashing", "fast_hash_size_kb"), 0),
        (("hashing", "cache_slice_size_kb"), 0),
    ],
)
def test_non_positive_numbers_are_rejected(
    minimal_config: dict[str, Any], path: tuple[str, ...], value: object
) -> None:
    set_path(minimal_config, path, value)
    with pytest.raises(ValidationError):
        validate(minimal_config)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("scan_workers", 0),
        ("scan_workers", -1),
        ("progress_interval_seconds", 0),
    ],
)
def test_non_positive_device_numbers_are_rejected(minimal_config: dict[str, Any], field: str, value: object) -> None:
    device(minimal_config, "pc")[field] = value
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_android_requires_serial(minimal_config: dict[str, Any]) -> None:
    add_device(minimal_config, {"id": "phone", "kind": "android", "name": "Phone"})
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_device_kind_is_required_and_known(minimal_config: dict[str, Any]) -> None:
    device(minimal_config, "pc").pop("kind")
    with pytest.raises(ValidationError):
        validate(minimal_config)

    minimal_config = config_data()
    device(minimal_config, "pc")["kind"] = "linux"
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_master_must_be_a_configured_device_id(minimal_config: dict[str, Any]) -> None:
    minimal_config["devices"]["master"] = "windows"
    with pytest.raises(ValidationError):
        validate(minimal_config)

    minimal_config["devices"]["master"] = "missing"
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_master_must_be_enabled(minimal_config: dict[str, Any]) -> None:
    device(minimal_config, "pc")["enabled"] = False
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_bidirectional_requires_both_kinds(minimal_config: dict[str, Any]) -> None:
    minimal_config["devices"]["master"] = "bidirectional"
    with pytest.raises(ValidationError):
        validate(minimal_config)

    add_device(minimal_config, {"id": "phone", "kind": "android", "name": "Phone", "serial": "emulator-5554"})
    config = validate(minimal_config)
    assert config.devices.master == "bidirectional"


def test_at_least_one_device_must_be_enabled(minimal_config: dict[str, Any]) -> None:
    device(minimal_config, "pc")["enabled"] = False
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_device_ids_must_be_unique(minimal_config: dict[str, Any]) -> None:
    add_device(minimal_config, {"id": "pc", "kind": "android", "name": "Phone", "serial": "emulator-5554"})
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_reserved_device_id_is_rejected(minimal_config: dict[str, Any]) -> None:
    device(minimal_config, "pc")["id"] = "bidirectional"
    minimal_config["devices"]["master"] = "bidirectional"
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_devices_section_is_required() -> None:
    with pytest.raises(ValidationError):
        validate({"schema_version": 1})


def test_device_list_must_not_be_empty(minimal_config: dict[str, Any]) -> None:
    minimal_config["devices"]["items"] = []
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_matching_rule_ids_and_priorities_are_unique(minimal_config: dict[str, Any]) -> None:
    rules = [
        {"id": "one", "kind": "fast_hash", "priority": 10},
        {"id": "two", "kind": "full_hash", "priority": 10},
    ]
    set_path(minimal_config, ("matching", "rules"), rules)
    with pytest.raises(ValidationError):
        validate(minimal_config)

    rules[1]["priority"] = 20
    rules[1]["id"] = "one"
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_matching_rule_kind_and_fields_are_strict(minimal_config: dict[str, Any]) -> None:
    set_path(minimal_config, ("matching", "rules"), [{"id": "x", "kind": "unknown", "priority": 1}])
    with pytest.raises(ValidationError):
        validate(minimal_config)

    set_path(
        minimal_config,
        ("matching", "rules"),
        [{"id": "x", "kind": "fast_hash", "priority": 1, "min_similarity": 0.5}],
    )
    with pytest.raises(ValidationError):
        validate(minimal_config)


@pytest.mark.parametrize("similarity", [-0.1, 1.1])
def test_min_similarity_range(minimal_config: dict[str, Any], similarity: float) -> None:
    set_path(
        minimal_config,
        ("matching", "rules"),
        [
            {
                "id": "tags",
                "kind": "tags",
                "priority": 1,
                "min_similarity": similarity,
            }
        ],
    )
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_rule_weight_must_be_non_negative(minimal_config: dict[str, Any]) -> None:
    set_path(minimal_config, ("matching", "rules"), [{"id": "x", "kind": "fast_hash", "priority": 1, "weight": -1}])
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_accept_score_range(minimal_config: dict[str, Any]) -> None:
    minimal_config["matching"] = {"accept_score": 1.5}
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_telegram_enabled_requires_allowlist(minimal_config: dict[str, Any]) -> None:
    minimal_config["telegram"] = {"enabled": True}
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_telegram_allowlist_is_unique_and_positive(minimal_config: dict[str, Any]) -> None:
    minimal_config["telegram"] = {"allowed_user_ids": [1, 1]}
    with pytest.raises(ValidationError):
        validate(minimal_config)

    minimal_config["telegram"] = {"allowed_user_ids": [0]}
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_library_extensions_are_normalized(minimal_config: dict[str, Any]) -> None:
    minimal_config["library"] = {
        "audio_extensions": ["MP3", ".Flac"],
        "playlist_extensions": [".M3U8"],
    }
    config = validate(minimal_config)
    assert config.library.audio_extensions == (TrackFormat.MP3, TrackFormat.FLAC)
    assert config.library.playlist_extensions == (PlaylistFormat.M3U8,)


def test_unknown_library_extension_is_rejected(minimal_config: dict[str, Any]) -> None:
    minimal_config["library"] = {"audio_extensions": ["mp3", "exe"]}
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_empty_library_extensions_are_rejected(minimal_config: dict[str, Any]) -> None:
    minimal_config["library"] = {"audio_extensions": []}
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_playlist_format_and_encoding_are_validated(minimal_config: dict[str, Any]) -> None:
    minimal_config["playlists"] = {"format": "wav", "encoding": "utf-8"}
    with pytest.raises(ValidationError):
        validate(minimal_config)

    minimal_config["playlists"] = {"format": "m3u8", "encoding": "cp1251"}
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_pair_file_paths_must_not_be_empty(minimal_config: dict[str, Any]) -> None:
    minimal_config["files"] = {"directory_pairs": "", "playlist_pairs": "config/playlist_pairs.yaml"}
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_invalid_database_url_is_rejected(minimal_config: dict[str, Any]) -> None:
    minimal_config["database"] = {"url": "not a database url"}
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_log_level_is_enum(minimal_config: dict[str, Any]) -> None:
    minimal_config["logging"] = {"level": "debug"}
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_config_models_are_frozen(minimal_config: dict[str, Any]) -> None:
    config = validate(minimal_config)
    with pytest.raises(ValidationError):
        config.schema_version = 2  # type: ignore[misc]


def test_catalog_defaults_preserve_current_behavior() -> None:
    catalog = validate(config_data()).library.catalog

    assert catalog.tag_mode is TagMode.NORMAL
    assert catalog.android_metadata_mode is AndroidMetadataMode.FULL
    assert catalog.android_metadata_max_bytes == 8 * 1024 * 1024
    assert catalog.android_metadata_chunk_bytes == 128 * 1024


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("strict", TagMode.STRICT), ("normal", TagMode.NORMAL), ("lenient", TagMode.LENIENT)],
)
def test_catalog_tag_mode_accepts_known_values(minimal_config: dict[str, Any], raw: str, expected: TagMode) -> None:
    set_path(minimal_config, ("library", "catalog", "tag_mode"), raw)
    assert validate(minimal_config).library.catalog.tag_mode is expected


def test_catalog_tag_mode_rejects_unknown_value(minimal_config: dict[str, Any]) -> None:
    set_path(minimal_config, ("library", "catalog", "tag_mode"), "aggressive")
    with pytest.raises(ValidationError):
        validate(minimal_config)


def test_partial_android_metadata_requires_finite_fast_hash(minimal_config: dict[str, Any]) -> None:
    set_path(minimal_config, ("hashing", "fast_hash_size_kb"), None)
    set_path(minimal_config, ("library", "catalog", "android_metadata_mode"), "partial")
    with pytest.raises(ValidationError, match=r"finite hashing\.fast_hash_size_kb"):
        validate(minimal_config)

    set_path(minimal_config, ("hashing", "fast_hash_size_kb"), 128)
    config = validate(minimal_config)
    assert config.library.catalog.android_metadata_mode is AndroidMetadataMode.PARTIAL


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("library", "catalog", "android_metadata_chunk_bytes"), 64 * 1024 - 1),
        (("library", "catalog", "android_metadata_chunk_bytes"), 256 * 1024 + 1),
    ],
)
def test_android_metadata_chunk_bounds_are_enforced(
    minimal_config: dict[str, Any], path: tuple[str, ...], value: object
) -> None:
    set_path(minimal_config, path, value)
    with pytest.raises(ValidationError, match="between 64 KiB and 256 KiB"):
        validate(minimal_config)


def test_android_metadata_chunk_must_not_exceed_budget(minimal_config: dict[str, Any]) -> None:
    set_path(minimal_config, ("library", "catalog", "android_metadata_max_bytes"), 64 * 1024)
    set_path(minimal_config, ("library", "catalog", "android_metadata_chunk_bytes"), 128 * 1024)
    with pytest.raises(ValidationError, match="must not exceed"):
        validate(minimal_config)


@pytest.mark.parametrize("policy", ["newest", "ask", "pc"])
def test_conflict_policy_accepts_keywords_and_enabled_device(minimal_config: dict[str, Any], policy: str) -> None:
    minimal_config["devices"]["conflict_policy"] = policy
    assert validate(minimal_config).devices.conflict_policy == policy


@pytest.mark.parametrize("policy", ["prefer_windows", "prefer_android"])
def test_conflict_policy_rejects_removed_values(minimal_config: dict[str, Any], policy: str) -> None:
    minimal_config["devices"]["conflict_policy"] = policy
    with pytest.raises(ValidationError, match="was removed; use a configured device id"):
        validate(minimal_config)


def test_conflict_policy_rejects_unknown_and_disabled_devices(minimal_config: dict[str, Any]) -> None:
    minimal_config["devices"]["conflict_policy"] = "missing"
    with pytest.raises(ValidationError, match="not a configured device id"):
        validate(minimal_config)

    add_device(
        minimal_config,
        {"id": "phone", "kind": "android", "name": "Phone", "serial": "emulator-5554", "enabled": False},
    )
    minimal_config["devices"]["conflict_policy"] = "phone"
    with pytest.raises(ValidationError, match="must be an enabled device"):
        validate(minimal_config)


def test_rule_union_accepts_all_builtin_kinds(minimal_config: dict[str, Any]) -> None:
    set_path(
        minimal_config,
        ("matching", "rules"),
        [
            {"id": "tags", "kind": "tags", "priority": 1},
            {"id": "filename", "kind": "filename", "priority": 2},
            {"id": "fast", "kind": "fast_hash", "priority": 3},
            {"id": "full", "kind": "full_hash", "priority": 4},
        ],
    )
    config = validate(minimal_config)
    kinds: list[MatchRuleConfig] = list(config.matching.rules)
    assert [rule.kind for rule in kinds] == ["tags", "filename", "fast_hash", "full_hash"]
