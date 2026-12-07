"""YAML configuration layer (ADR-0005, ADR-0025).

The package owns `config/config.yaml` and the two standalone pair files. It
provides strict pydantic schemas, loaders, atomic branch writers, typed stores,
converters to domain/runtime values and secret loading from `.env`.
"""

# ruff: noqa: I001

import importlib
from typing import TYPE_CHECKING, Any

# The legacy domain filter cycle between tracks and playlists only resolves
# when the tracks package is imported first. Configuration imports both format
# enums, so preload tracks before any other configuration import.
import syncope.domain.tracks.models  # noqa: F401

from syncope.config.converters import (
    AdbOptions,
    ConfigFiles,
    DatabaseOptions,
    DeletionPolicy,
    HashingPolicy,
    LoggingOptions,
    RuntimePaths,
    adb_options,
    apply_env_overrides,
    catalog_extensions,
    catalog_policy,
    config_files,
    conflict_device_id,
    database_options,
    deletion_policy,
    domain_devices,
    effective_matching_rules,
    enabled_matching_rules,
    from_playlist_pair,
    from_playlist_pairs,
    hashing_policy,
    logging_options,
    playlist_policy,
    resolved_database_url,
    runtime_paths,
    sync_topology,
    to_deletion_planning_settings,
    to_deletion_playlists_policy,
    to_directory_pairs,
    to_full_sync_settings,
    to_matching_settings,
    to_playlist_pairs,
    to_playlist_sync_settings,
    validate_playlist_pairs,
)
from syncope.config.loader import (
    default_config_path,
    default_directory_pairs_path,
    default_playlist_pairs_path,
    load_config,
    load_directory_pairs,
    load_playlist_pairs,
    load_yaml_model,
)
from syncope.config.models import (
    AdbConfig,
    AndroidDeviceConfig,
    AppConfig,
    CatalogConfig,
    ConfigModel,
    ConflictPolicy,
    DatabaseConfig,
    DeletionConfig,
    DeletionOmniConfig,
    DeletionPlaylistsConfig,
    DeviceConfig,
    DevicesConfig,
    FastHashRuleConfig,
    FileStructureConfig,
    FilesConfig,
    FilenameRuleConfig,
    FullHashRuleConfig,
    HashingConfig,
    I18nConfig,
    LibraryConfig,
    LogLevel,
    LoggingConfig,
    MatchRuleBase,
    MatchRuleConfig,
    MatchingConfig,
    PathsConfig,
    PlaylistsConfig,
    TagsRuleConfig,
    TelegramConfig,
    WindowsDeviceConfig,
)
from syncope.config.pairs import (
    DirectoryPairConfig,
    DirectoryPairExcludedConfig,
    DirectoryPairsConfig,
    DirectoryTargetsConfig,
    PlaylistMatchKind,
    PlaylistPairConfig,
    PlaylistPairSource,
    PlaylistPairsConfig,
    PlaylistRefConfig,
)

if TYPE_CHECKING:
    from syncope.config.pair_adapters import ConfigPlaylistPairStore
    from syncope.config.pairs_store import PlaylistPairStore
    from syncope.config.secrets import Secrets, validate_secrets
    from syncope.config.store import ConfigStore, DirectoryPairsStore, YamlConfigStore


_LAZY_EXPORTS: dict[str, str] = {
    "ConfigPlaylistPairStore": "syncope.config.pair_adapters",
    "ConfigStore": "syncope.config.store",
    "DirectoryPairsStore": "syncope.config.store",
    "PlaylistPairStore": "syncope.config.pairs_store",
    "Secrets": "syncope.config.secrets",
    "YamlConfigStore": "syncope.config.store",
    "validate_secrets": "syncope.config.secrets",
}


def __getattr__(name: str) -> Any:
    """Load YAML stores and secret helpers only on first access."""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


__all__ = [
    "AdbConfig",
    "AdbOptions",
    "AndroidDeviceConfig",
    "AppConfig",
    "CatalogConfig",
    "ConfigFiles",
    "ConfigModel",
    "ConfigPlaylistPairStore",
    "ConfigStore",
    "ConflictPolicy",
    "DatabaseConfig",
    "DatabaseOptions",
    "DeletionConfig",
    "DeletionOmniConfig",
    "DeletionPlaylistsConfig",
    "DeletionPolicy",
    "DeviceConfig",
    "DevicesConfig",
    "DirectoryPairConfig",
    "DirectoryPairExcludedConfig",
    "DirectoryPairsConfig",
    "DirectoryPairsStore",
    "DirectoryTargetsConfig",
    "FastHashRuleConfig",
    "FileStructureConfig",
    "FilenameRuleConfig",
    "FilesConfig",
    "FullHashRuleConfig",
    "HashingConfig",
    "HashingPolicy",
    "I18nConfig",
    "LibraryConfig",
    "LogLevel",
    "LoggingConfig",
    "LoggingOptions",
    "MatchRuleBase",
    "MatchRuleConfig",
    "MatchingConfig",
    "PathsConfig",
    "PlaylistMatchKind",
    "PlaylistPairConfig",
    "PlaylistPairSource",
    "PlaylistPairStore",
    "PlaylistPairsConfig",
    "PlaylistRefConfig",
    "PlaylistsConfig",
    "RuntimePaths",
    "Secrets",
    "TagsRuleConfig",
    "TelegramConfig",
    "WindowsDeviceConfig",
    "YamlConfigStore",
    "adb_options",
    "apply_env_overrides",
    "catalog_extensions",
    "catalog_policy",
    "config_files",
    "conflict_device_id",
    "database_options",
    "default_config_path",
    "default_directory_pairs_path",
    "default_playlist_pairs_path",
    "deletion_policy",
    "domain_devices",
    "effective_matching_rules",
    "enabled_matching_rules",
    "from_playlist_pair",
    "from_playlist_pairs",
    "hashing_policy",
    "load_config",
    "load_directory_pairs",
    "load_playlist_pairs",
    "load_yaml_model",
    "logging_options",
    "playlist_policy",
    "resolved_database_url",
    "runtime_paths",
    "sync_topology",
    "to_deletion_planning_settings",
    "to_deletion_playlists_policy",
    "to_directory_pairs",
    "to_full_sync_settings",
    "to_matching_settings",
    "to_playlist_pairs",
    "to_playlist_sync_settings",
    "validate_playlist_pairs",
    "validate_secrets",
]
