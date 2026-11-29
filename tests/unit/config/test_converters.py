"""Conversions from configuration to domain and runtime values."""

from copy import deepcopy
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url

from syncope.config.converters import (
    adb_options,
    apply_env_overrides,
    catalog_extensions,
    catalog_policy,
    config_files,
    conflict_device_id,
    database_options,
    domain_devices,
    enabled_matching_rules,
    hashing_policy,
    resolved_database_url,
    runtime_paths,
    sync_topology,
    validate_playlist_pairs,
)
from syncope.config.errors import ConfigValidationError
from syncope.config.models import AppConfig
from syncope.config.pairs import DirectoryPairsConfig, PlaylistPairsConfig
from syncope.domain.catalog.models import AndroidMetadataMode, TagMode
from syncope.domain.devices.models import DeviceId, DeviceKind
from syncope.domain.sync.models import FileStructureMode, SyncTopology
from unit.config.helpers import add_device, config_data, device

DIRECTORY_PAIRS: dict[str, object] = {
    "schema_version": 1,
    "targets": {"pc": "C:\\Music", "phone": "/storage/emulated/0/Music"},
    "pairs": [
        {
            "id": "music",
            "slot": "music",
            "paths": {"pc": "C:\\Music", "phone": "/storage/emulated/0/Music"},
            "excluded": {
                "pc": ["C:\\Music\\Temp"],
                "phone": ["/storage/emulated/0/Music/Temp"],
            },
        },
        {
            "id": "playlists",
            "slot": "playlists",
            "paths": {"pc": "C:\\Music\\Playlists", "phone": "/storage/emulated/0/Music/Playlists"},
        },
    ],
}

PLAYLIST_PAIRS: dict[str, object] = {
    "schema_version": 1,
    "pairs": [
        {
            "id": "road-trip",
            "name": "Road Trip",
            "source": "auto",
            "confidence": 0.9,
            "matched_by": "name",
            "master": None,
            "refs": {
                "pc": {"path": "C:\\Music\\Playlists\\Road Trip.m3u8", "name": "Road Trip"},
                "phone": {
                    "path": "/storage/emulated/0/Music/Playlists/Road Trip.m3u8",
                    "name": "Road Trip",
                },
            },
        }
    ],
}


def full_config() -> AppConfig:
    data = config_data()
    add_device(data, {"id": "phone", "kind": "android", "name": "Phone", "serial": "emulator-5554"})
    data["devices"]["master"] = "bidirectional"
    return AppConfig.model_validate(data)


def directory_pairs() -> DirectoryPairsConfig:
    return DirectoryPairsConfig.model_validate(DIRECTORY_PAIRS)


def test_sync_topology_mapping() -> None:
    windows = AppConfig.model_validate(config_data())
    assert sync_topology(windows) is SyncTopology.MASTER_PC

    android = config_data()
    android["devices"]["items"] = [{"id": "phone", "kind": "android", "name": "Phone", "serial": "emulator-5554"}]
    android["devices"]["master"] = "phone"
    assert sync_topology(AppConfig.model_validate(android)) is SyncTopology.MASTER_ANDROID
    assert sync_topology(full_config()) is SyncTopology.BIDIRECTIONAL


def test_file_structure_mode_is_domain_enum() -> None:
    assert AppConfig.model_validate(config_data()).file_structure.mode is FileStructureMode.PRESERVE_TREE


def test_hashing_policy_converts_kilobytes_to_bytes() -> None:
    config = AppConfig.model_validate(config_data())
    policy = hashing_policy(config)
    assert policy.fast_hash_bytes == 256 * 1024
    assert policy.cache_slice_bytes == 1024 * 1024
    assert policy.read_chunk_bytes == 1024 * 1024

    data = config_data()
    data["hashing"] = {"fast_hash_size_kb": None}
    policy = hashing_policy(AppConfig.model_validate(data))
    assert policy.fast_hash_bytes is None


def test_adb_options() -> None:
    options = adb_options(AppConfig.model_validate(config_data()))
    assert options.host == "127.0.0.1"
    assert options.port == 5037
    assert options.max_connections == 4


def test_database_options_resolve_relative_sqlite_path(tmp_path: Path) -> None:
    config = AppConfig.model_validate(config_data())
    options = database_options(config, tmp_path)
    assert options.url.startswith("sqlite+aiosqlite:")
    assert make_url(options.url).database == str((tmp_path / "data" / "syncope.sqlite3").resolve(strict=False))
    assert options.regex_timeout == 2.0
    assert options.busy_timeout == 30.0
    assert options.echo is False


def test_resolved_database_url_keeps_absolute_sqlite_path(tmp_path: Path) -> None:
    database = tmp_path / "absolute.sqlite3"
    data = config_data()
    data["database"] = {"url": f"sqlite+aiosqlite:///{database.as_posix()}"}
    resolved = resolved_database_url(AppConfig.model_validate(data), tmp_path / "elsewhere")
    assert make_url(resolved).database == str(database.resolve(strict=False))


def test_resolved_database_url_leaves_memory_and_non_sqlite(tmp_path: Path) -> None:
    data = config_data()
    data["database"] = {"url": "sqlite+aiosqlite:///:memory:"}
    assert resolved_database_url(AppConfig.model_validate(data), tmp_path) == "sqlite+aiosqlite:///:memory:"

    data["database"] = {"url": "postgresql+asyncpg://user:secret@localhost/db"}
    assert resolved_database_url(AppConfig.model_validate(data), tmp_path) == (
        "postgresql+asyncpg://user:secret@localhost/db"
    )


def test_runtime_paths_resolve_against_base_dir(tmp_path: Path) -> None:
    data = config_data()
    data["paths"] = {"data": "data", "cache": "cache", "tmp": "tmp", "logs": "logs", "reports": "reports"}
    paths = runtime_paths(AppConfig.model_validate(data), tmp_path)
    assert paths.data == (tmp_path / "data").resolve(strict=False)
    assert paths.cache == (tmp_path / "cache").resolve(strict=False)
    assert paths.logs == (tmp_path / "logs").resolve(strict=False)


def test_config_files_resolve_against_base_dir(tmp_path: Path) -> None:
    files = config_files(AppConfig.model_validate(config_data()), tmp_path)
    assert files.directory_pairs == (tmp_path / "config" / "directory_pairs.yaml").resolve(strict=False)
    assert files.playlist_pairs == (tmp_path / "config" / "playlist_pairs.yaml").resolve(strict=False)


def test_domain_devices_builds_enabled_devices() -> None:
    devices = domain_devices(full_config(), directory_pairs())

    assert [item.device_id.value for item in devices] == ["pc", "phone"]
    windows, android = devices
    assert windows.kind is DeviceKind.WINDOWS
    assert [root.raw for root in windows.roots] == ["C:\\Music", "C:\\Music\\Playlists"]
    assert windows.target_root.raw == "C:\\Music"
    assert windows.target_root.slot == "music"
    assert [(root.raw, root.slot) for root in windows.excluded] == [("C:\\Music\\Temp", "music")]
    assert android.kind is DeviceKind.ANDROID


def test_domain_devices_support_multiple_devices_of_one_kind() -> None:
    data = config_data()
    add_device(data, {"id": "laptop", "kind": "windows", "name": "Laptop"})
    add_device(data, {"id": "phone", "kind": "android", "name": "Phone", "serial": "emulator-5554"})
    data["devices"]["master"] = "bidirectional"

    pairs = deepcopy(DIRECTORY_PAIRS)
    pairs["targets"]["laptop"] = "D:\\Music"
    pairs["pairs"][0]["paths"]["laptop"] = "D:\\Music"
    pairs["pairs"][0]["excluded"]["laptop"] = ["D:\\Music\\Temp"]

    devices = domain_devices(AppConfig.model_validate(data), DirectoryPairsConfig.model_validate(pairs))
    assert [item.device_id.value for item in devices] == ["pc", "laptop", "phone"]
    assert devices[1].target_root.raw == "D:\\Music"


def test_domain_devices_carry_roles_and_playlist_target() -> None:
    data = deepcopy(DIRECTORY_PAIRS)
    pairs = data["pairs"]
    assert isinstance(pairs, list)
    pairs[0]["roles"] = {"pc": ["tracks"], "phone": ["tracks"]}
    pairs[1]["roles"] = {"pc": ["playlists"], "phone": ["playlists"]}
    data["playlist_targets"] = {
        "pc": "C:\\Music\\Playlists",
        "phone": "/storage/emulated/0/Music/Playlists",
    }
    config = DirectoryPairsConfig.model_validate(data)
    devices = domain_devices(full_config(), config)

    windows, android = devices
    assert [sorted(role.value for role in root.roles) for root in windows.roots] == [
        ["tracks"],
        ["playlists"],
    ]
    assert windows.playlist_target_root is not None
    assert windows.playlist_target_root.raw == "C:\\Music\\Playlists"
    assert android.target_root is not None and android.target_root.raw == "/storage/emulated/0/Music"


def test_domain_devices_skip_disabled_devices() -> None:
    data = config_data()
    add_device(
        data,
        {"id": "phone", "kind": "android", "name": "Phone", "serial": "emulator-5554", "enabled": False},
    )
    devices = domain_devices(AppConfig.model_validate(data), directory_pairs())
    assert [item.device_id.value for item in devices] == ["pc"]


def test_disabled_device_may_omit_its_target() -> None:
    data = config_data()
    add_device(
        data,
        {"id": "phone", "kind": "android", "name": "Phone", "serial": "emulator-5554", "enabled": False},
    )
    pairs = deepcopy(DIRECTORY_PAIRS)
    pairs["targets"] = {"pc": "C:\\Music"}
    devices = domain_devices(AppConfig.model_validate(data), DirectoryPairsConfig.model_validate(pairs))
    assert [item.device_id.value for item in devices] == ["pc"]


def test_domain_devices_require_a_target_for_enabled_devices() -> None:
    data = config_data()
    add_device(data, {"id": "phone", "kind": "android", "name": "Phone", "serial": "emulator-5554"})
    data["devices"]["master"] = "bidirectional"
    pairs = deepcopy(DIRECTORY_PAIRS)
    pairs["targets"] = {"pc": "C:\\Music"}
    with pytest.raises(ConfigValidationError):
        domain_devices(AppConfig.model_validate(data), DirectoryPairsConfig.model_validate(pairs))


def test_domain_devices_reject_unknown_device_ids() -> None:
    pairs = deepcopy(DIRECTORY_PAIRS)
    pairs["pairs"][0]["paths"]["unknown"] = "D:\\Music"
    pairs["pairs"][0]["excluded"]["unknown"] = ["D:\\Music\\Temp"]
    with pytest.raises(ConfigValidationError, match="unknown device ids"):
        domain_devices(AppConfig.model_validate(config_data()), DirectoryPairsConfig.model_validate(pairs))


def test_validate_playlist_pairs() -> None:
    config = full_config()
    pairs = PlaylistPairsConfig.model_validate(PLAYLIST_PAIRS)
    validate_playlist_pairs(config, pairs)


def test_validate_playlist_pairs_rejects_unknown_device() -> None:
    data = deepcopy(PLAYLIST_PAIRS)
    data["pairs"][0]["refs"]["unknown"] = {
        "path": "D:\\Music\\Playlists\\Road Trip.m3u8",
        "name": "Road Trip",
    }
    pairs = PlaylistPairsConfig.model_validate(data)
    with pytest.raises(ConfigValidationError, match="unknown device ids"):
        validate_playlist_pairs(full_config(), pairs)


def test_validate_playlist_pairs_rejects_wrong_platform() -> None:
    data = deepcopy(PLAYLIST_PAIRS)
    data["pairs"][0]["refs"]["pc"]["path"] = "/home/music/Road Trip.m3u8"
    pairs = PlaylistPairsConfig.model_validate(data)
    with pytest.raises(ConfigValidationError, match="not valid for device"):
        validate_playlist_pairs(full_config(), pairs)


def test_enabled_matching_rules_are_filtered_and_sorted() -> None:
    data = config_data()
    data["matching"] = {
        "rules": [
            {"id": "late", "kind": "full_hash", "priority": 30},
            {"id": "disabled", "kind": "filename", "priority": 5, "enabled": False},
            {"id": "early", "kind": "fast_hash", "priority": 10},
        ]
    }
    rules = enabled_matching_rules(AppConfig.model_validate(data))
    assert [rule.id for rule in rules] == ["early", "late"]


def test_apply_env_overrides_does_not_mutate_the_original() -> None:
    config = full_config()
    runtime = apply_env_overrides(
        config,
        {
            "SYNCOPE_DATABASE_URL": "sqlite+aiosqlite:///:memory:",
            "SYNCOPE_ANDROID_SERIAL": "override-5554",
        },
    )
    assert runtime.database.url == "sqlite+aiosqlite:///:memory:"
    assert device(runtime.model_dump(), "phone")["serial"] == "override-5554"
    assert config.database.url != runtime.database.url
    assert device(config.model_dump(), "phone")["serial"] == "emulator-5554"


def test_apply_env_overrides_requires_exactly_one_enabled_android() -> None:
    with pytest.raises(ConfigValidationError):
        apply_env_overrides(AppConfig.model_validate(config_data()), {"SYNCOPE_ANDROID_SERIAL": "emulator-5554"})

    data = config_data()
    add_device(data, {"id": "phone", "kind": "android", "name": "Phone", "serial": "one"})
    add_device(data, {"id": "tablet", "kind": "android", "name": "Tablet", "serial": "two"})
    with pytest.raises(ConfigValidationError):
        apply_env_overrides(AppConfig.model_validate(data), {"SYNCOPE_ANDROID_SERIAL": "emulator-5554"})


def test_catalog_policy_converts_limits_and_extension_aliases() -> None:
    config = AppConfig.model_validate(config_data())
    extensions = catalog_extensions(config)
    assert {"mp3", "flac", "dsf", "dff", "dsd"} <= extensions
    policy = catalog_policy(config)
    assert policy.audio_extensions == extensions
    assert policy.hashing.fast_hash_bytes == config.hashing.fast_hash_size_kb * 1024
    assert policy.hashing.max_cache_bytes == config.library.catalog.max_cache_bytes
    assert policy.hashing.max_file_bytes == config.library.catalog.max_file_bytes
    assert policy.batch_size == config.library.catalog.batch_size
    assert policy.tag_mode is TagMode.NORMAL
    assert policy.android.metadata_mode is AndroidMetadataMode.FULL
    assert policy.android.metadata_max_bytes == config.library.catalog.android_metadata_max_bytes
    assert policy.android.metadata_chunk_bytes == config.library.catalog.android_metadata_chunk_bytes


def test_catalog_policy_carries_partial_android_and_tag_mode() -> None:
    data = config_data()
    data["library"] = {
        "catalog": {
            "tag_mode": "lenient",
            "android_metadata_mode": "partial",
            "android_metadata_max_bytes": 1024 * 1024,
            "android_metadata_chunk_bytes": 64 * 1024,
        }
    }
    policy = catalog_policy(AppConfig.model_validate(data))
    assert policy.tag_mode is TagMode.LENIENT
    assert policy.android.metadata_mode is AndroidMetadataMode.PARTIAL
    assert policy.android.metadata_max_bytes == 1024 * 1024
    assert policy.android.metadata_chunk_bytes == 64 * 1024


def test_conflict_device_id_maps_keywords_to_none() -> None:
    config = AppConfig.model_validate(config_data())
    assert conflict_device_id(config) is None

    data = config_data()
    data["devices"]["conflict_policy"] = "ask"
    assert conflict_device_id(AppConfig.model_validate(data)) is None


def test_conflict_device_id_returns_configured_enabled_device() -> None:
    data = config_data()
    add_device(data, {"id": "phone", "kind": "android", "name": "Phone", "serial": "emulator-5554"})
    data["devices"]["conflict_policy"] = "phone"
    assert conflict_device_id(AppConfig.model_validate(data)) == DeviceId("phone")
