"""Conversions from configuration models to domain and runtime values (ADR-0025)."""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url

from syncope.application.dto.catalog import AndroidCatalogPolicy, CatalogHashingPolicy, CatalogPolicy
from syncope.application.dto.playlists import PlaylistScanPolicy
from syncope.application.matching.ports import (
    FastHashRuleSpec,
    FilenameRuleSpec,
    FullHashRuleSpec,
    MatchingRuleSpec,
    TagsRuleSpec,
)
from syncope.application.settings.pairs import DirectoryPair, DirectoryPairs, PlaylistPair, PlaylistPairs, PlaylistRef
from syncope.application.settings.policies import (
    DeletionPlanningSettings,
    DeletionPlaylistsPolicy,
    DeletionPolicy,
    FullSyncSettings,
    MatchingSettings,
    PlaylistSyncSettings,
)
from syncope.config import defaults
from syncope.config.errors import ConfigValidationError
from syncope.config.loader import validate_model
from syncope.config.models import (
    AppConfig,
    ConflictPolicy,
    DeletionConfig,
    DeviceConfig,
    FastHashRuleConfig,
    FilenameRuleConfig,
    FullHashRuleConfig,
    MatchingConfig,
    MatchRuleConfig,
    TagsRuleConfig,
)
from syncope.config.pairs import (
    DirectoryPairsConfig,
    PlaylistPairConfig,
    PlaylistPairsConfig,
    PlaylistRefConfig,
    infer_device_kind,
)
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot, RootRole, device_path, path_key
from syncope.domain.sync.models import SyncTopology
from syncope.domain.tracks.models import TrackFormat
from syncope.exceptions import DomainError


@dataclass(frozen=True, slots=True)
class RuntimePaths:
    """Absolute application paths resolved against the project base directory."""

    data: Path
    cache: Path
    tmp: Path
    logs: Path
    reports: Path


@dataclass(frozen=True, slots=True)
class ConfigFiles:
    """Absolute paths of the standalone pair files."""

    directory_pairs: Path
    playlist_pairs: Path


@dataclass(frozen=True, slots=True)
class DatabaseOptions:
    """Database options with a resolved SQLite URL."""

    url: str
    regex_timeout: float
    busy_timeout: float
    echo: bool


@dataclass(frozen=True, slots=True)
class HashingPolicy:
    """Hashing sizes converted from kilobytes to bytes."""

    fast_hash_bytes: int | None
    full_hash_enabled: bool
    concurrent_cache_workers: int
    cache_slice_bytes: int
    read_chunk_bytes: int


@dataclass(frozen=True, slots=True)
class AdbOptions:
    """ADB gateway options."""

    host: str
    port: int
    connect_timeout: float
    read_timeout: float
    write_timeout: float
    max_connections: int


@dataclass(frozen=True, slots=True)
class LoggingOptions:
    """Logging runtime options with a resolved optional file path."""

    level: int
    file: Path | None
    max_bytes: int
    backup_count: int
    console: bool


_LOG_LEVELS: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


def _resolve_path(raw: str, base_dir: Path) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve(strict=False)


def runtime_paths(config: AppConfig, base_dir: Path) -> RuntimePaths:
    """Resolve every `paths.*` value against `base_dir`."""
    return RuntimePaths(
        data=_resolve_path(config.paths.data, base_dir),
        cache=_resolve_path(config.paths.cache, base_dir),
        tmp=_resolve_path(config.paths.tmp, base_dir),
        logs=_resolve_path(config.paths.logs, base_dir),
        reports=_resolve_path(config.paths.reports, base_dir),
    )


def config_files(config: AppConfig, base_dir: Path) -> ConfigFiles:
    """Resolve `files.directory_pairs` and `files.playlist_pairs` against `base_dir`."""
    return ConfigFiles(
        directory_pairs=_resolve_path(config.files.directory_pairs, base_dir),
        playlist_pairs=_resolve_path(config.files.playlist_pairs, base_dir),
    )


def resolved_database_url(config: AppConfig, base_dir: Path) -> str:
    """Resolve a relative SQLite database path; leave other URLs untouched."""
    url = make_url(config.database.url)
    if not url.drivername.startswith("sqlite"):
        return config.database.url
    database = url.database
    if not database or database == ":memory:" or database.startswith("file:"):
        return config.database.url
    path = Path(database).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return url.set(database=str(path.resolve(strict=False))).render_as_string(hide_password=False)


def database_options(config: AppConfig, base_dir: Path) -> DatabaseOptions:
    """Build database options with a resolved URL."""
    return DatabaseOptions(
        url=resolved_database_url(config, base_dir),
        regex_timeout=config.database.regex_timeout_seconds,
        busy_timeout=config.database.busy_timeout_seconds,
        echo=config.database.echo,
    )


def hashing_policy(config: AppConfig) -> HashingPolicy:
    """Convert kilobyte sizes to bytes; `null` stays `None` (whole file)."""
    hashing = config.hashing
    return HashingPolicy(
        fast_hash_bytes=hashing.fast_hash_size_kb * 1024 if hashing.fast_hash_size_kb is not None else None,
        full_hash_enabled=hashing.full_hash_enabled,
        concurrent_cache_workers=hashing.concurrent_cache_workers,
        cache_slice_bytes=hashing.cache_slice_size_kb * 1024,
        read_chunk_bytes=hashing.read_chunk_size_kb * 1024,
    )


_EXTENSION_ALIASES: dict[TrackFormat, tuple[str, ...]] = {
    TrackFormat.DSD: ("dsd", "dsf", "dff"),
    TrackFormat.AIFF: ("aiff", "aif"),
}


def catalog_extensions(config: AppConfig) -> frozenset[str]:
    """Accepted file extensions, including DSF/DFF for the DSD family."""
    extensions: set[str] = set()
    for track_format in config.library.audio_extensions:
        extensions.update(_EXTENSION_ALIASES.get(track_format, (track_format.value,)))
    return frozenset(extensions)


def catalog_policy(config: AppConfig) -> CatalogPolicy:
    """Build the frozen application policy consumed by catalog scans."""
    hashing = hashing_policy(config)
    catalog = config.library.catalog
    return CatalogPolicy(
        audio_extensions=catalog_extensions(config),
        hashing=CatalogHashingPolicy(
            fast_hash_bytes=hashing.fast_hash_bytes,
            full_hash_enabled=hashing.full_hash_enabled,
            concurrent_workers=hashing.concurrent_cache_workers,
            read_chunk_bytes=hashing.read_chunk_bytes,
            max_cache_bytes=catalog.max_cache_bytes,
            max_file_bytes=catalog.max_file_bytes,
        ),
        batch_size=catalog.batch_size,
        tag_mode=catalog.tag_mode,
        android=AndroidCatalogPolicy(
            metadata_mode=catalog.android_metadata_mode,
            metadata_max_bytes=catalog.android_metadata_max_bytes,
            metadata_chunk_bytes=catalog.android_metadata_chunk_bytes,
        ),
    )


def playlist_policy(config: AppConfig) -> PlaylistScanPolicy:
    """Build the fixed-limit playlist discovery policy from enabled extensions."""
    return PlaylistScanPolicy(
        extensions=frozenset(
            extension.value.strip().lower().lstrip(".") for extension in config.library.playlist_extensions
        )
    )


def conflict_device_id(config: AppConfig) -> DeviceId | None:
    """Configured device selected by `devices.conflict_policy`, or `None` for keywords."""
    value = config.devices.conflict_policy
    if value in {policy.value for policy in ConflictPolicy}:
        return None
    return DeviceId(value)


def adb_options(config: AppConfig) -> AdbOptions:
    """Build ADB gateway options."""
    adb = config.adb
    return AdbOptions(
        host=adb.host,
        port=adb.port,
        connect_timeout=adb.connect_timeout_seconds,
        read_timeout=adb.read_timeout_seconds,
        write_timeout=adb.write_timeout_seconds,
        max_connections=adb.max_connections,
    )


def logging_options(config: AppConfig, base_dir: Path) -> LoggingOptions:
    """Build logging options; `logging.file` is resolved against an absolute `base_dir`."""
    base = Path(base_dir).expanduser()
    if not base.is_absolute():
        raise ConfigValidationError("logging base_dir must be absolute")
    base = base.resolve(strict=False)
    logging_config = config.logging
    level = _LOG_LEVELS.get(logging_config.level.value)
    if level is None:
        raise ConfigValidationError(f"unsupported logging level {logging_config.level.value!r}")
    file = None if logging_config.file is None else _resolve_path(logging_config.file, base)
    return LoggingOptions(
        level=level,
        file=file,
        max_bytes=logging_config.max_bytes,
        backup_count=logging_config.backup_count,
        console=logging_config.console,
    )


def _containing_root(
    kind: DeviceKind,
    raw: str,
    roots: list[tuple[str, str]],
) -> tuple[str, str] | None:
    path = device_path(kind, raw)
    matches = [(slot, root) for slot, root in roots if path.is_relative_to(device_path(kind, root))]
    if not matches:
        return None
    return max(matches, key=lambda item: len(device_path(kind, item[1]).parts))


def _configured_roots(
    descriptor: DeviceConfig,
    directory_pairs: DirectoryPairsConfig,
) -> list[tuple[str, str, tuple[RootRole, ...]]]:
    roots: list[tuple[str, str, tuple[RootRole, ...]]] = []
    for pair in directory_pairs.pairs:
        if descriptor.id in pair.paths:
            roots.append((pair.slot, pair.paths[descriptor.id], pair.roles_for(descriptor.id)))
    return roots


def _target_root(
    kind: DeviceKind,
    descriptor_id: str,
    raw: str | None,
    roots: list[tuple[str, str, tuple[RootRole, ...]]],
    role: RootRole,
    label: str,
) -> DeviceRoot | None:
    if raw is None:
        return None
    if infer_device_kind(raw) is not kind:
        raise ConfigValidationError(f"{label} {raw!r} of device {descriptor_id!r} is not a {kind.value} path")
    key = path_key(kind, raw)
    selected = next(((slot, value, roles) for slot, value, roles in roots if path_key(kind, value) == key), None)
    if selected is None:
        raise ConfigValidationError(f"{label} {raw!r} must be one of the configured roots of {descriptor_id!r}")
    if role not in selected[2]:
        raise ConfigValidationError(f"{label} {raw!r} must have the {role.value} role")
    return DeviceRoot(raw=selected[1], slot=selected[0], roles=frozenset(selected[2]))


def build_domain_device(descriptor: DeviceConfig, directory_pairs: DirectoryPairsConfig) -> Device:
    """Build one enabled domain device from its descriptor and the pair file.

    Used both by `domain_devices` and by the read-only registry, which reports
    a per-device configuration error instead of hiding every other device.
    """
    kind = DeviceKind(descriptor.kind)
    roots = _configured_roots(descriptor, directory_pairs)
    if not roots:
        raise ConfigValidationError(f"enabled {kind.value} device {descriptor.id!r} has no roots in directory_pairs")
    track_roots = [item for item in roots if RootRole.TRACKS in item[2]]
    target = directory_pairs.targets.root.get(descriptor.id)
    if target is None and track_roots:
        raise ConfigValidationError(f"enabled {kind.value} device {descriptor.id!r} requires a directory target")
    target_root = _target_root(kind, descriptor.id, target, roots, RootRole.TRACKS, "directory target")
    playlist_target_root = _target_root(
        kind,
        descriptor.id,
        directory_pairs.playlist_targets.root.get(descriptor.id),
        roots,
        RootRole.PLAYLISTS,
        "playlist target",
    )

    excluded: list[DeviceRoot] = []
    for pair in directory_pairs.pairs:
        for raw in pair.excluded.root.get(descriptor.id, ()):
            containing = _containing_root(kind, raw, [(slot, value) for slot, value, _roles in roots])
            if containing is None:
                raise ConfigValidationError(f"excluded {kind.value} path {raw!r} is not inside any configured root")
            excluded.append(DeviceRoot(raw=raw, slot=containing[0]))

    try:
        return Device(
            device_id=DeviceId(descriptor.id),
            kind=kind,
            roots=tuple(DeviceRoot(raw=raw, slot=slot, roles=frozenset(roles)) for slot, raw, roles in roots),
            target_root=target_root,
            excluded=tuple(excluded),
            playlist_target_root=playlist_target_root,
            name=descriptor.name,
        )
    except DomainError as exc:
        raise ConfigValidationError(f"invalid device layout: {exc}") from exc


def domain_devices(config: AppConfig, directory_pairs: DirectoryPairsConfig) -> tuple[Device, ...]:
    """Build enabled domain devices from descriptors and directory pairs.

    Roots, targets and exclusions are keyed by device id in
    `directory_pairs.yaml`; a disabled device is skipped and does not require a
    target. Domain and cross-file violations are reported as
    `ConfigValidationError`.
    """
    by_id = {device.id: device for device in config.devices.items}
    referenced: set[str] = set(directory_pairs.targets.root)
    referenced.update(directory_pairs.playlist_targets.root)
    for pair in directory_pairs.pairs:
        referenced.update(pair.paths)
        referenced.update(pair.excluded.root)
    unknown = referenced - by_id.keys()
    if unknown:
        raise ConfigValidationError(f"directory_pairs references unknown device ids: {', '.join(sorted(unknown))}")
    for targets in (directory_pairs.targets.root, directory_pairs.playlist_targets.root):
        for device_id, raw in targets.items():
            descriptor = by_id[device_id]
            try:
                device_path(DeviceKind(descriptor.kind), raw)
            except DomainError as exc:
                raise ConfigValidationError(f"directory target {raw!r} is not valid for device {device_id!r}") from exc

    return tuple(
        build_domain_device(descriptor, directory_pairs) for descriptor in config.devices.items if descriptor.enabled
    )


def to_directory_pairs(config: DirectoryPairsConfig) -> DirectoryPairs:
    """Convert the persisted directory pair schema to application values."""
    return DirectoryPairs(
        schema_version=config.schema_version,
        targets=dict(config.targets.root),
        playlist_targets=dict(config.playlist_targets.root),
        pairs=tuple(
            DirectoryPair(
                id=pair.id,
                slot=pair.slot,
                paths=dict(pair.paths),
                excluded={device_id: tuple(paths) for device_id, paths in pair.excluded.root.items()},
                roles={device_id: tuple(roles) for device_id, roles in pair.roles.items()},
            )
            for pair in config.pairs
        ),
    )


def to_playlist_sync_settings(config: AppConfig) -> PlaylistSyncSettings:
    """Build playlist planning settings from the YAML schema."""
    return PlaylistSyncSettings(
        devices_master=config.devices.master,
        playlist_format=config.playlists.format,
        playlist_extensions=frozenset(config.library.playlist_extensions),
        audio_extensions=frozenset(config.library.audio_extensions),
        create_missing=config.playlists.create_missing,
        duplicates=config.playlists.duplicates,
        missing_entries=config.playlists.missing_entries,
        matching_fingerprint_payload=config.matching.model_dump(mode="json"),
    )


def to_playlist_pairs(config: PlaylistPairsConfig) -> PlaylistPairs:
    """Convert the persisted pair schema to application values."""
    return PlaylistPairs(
        schema_version=config.schema_version,
        pairs=tuple(
            PlaylistPair(
                id=pair.id,
                name=pair.name,
                source=pair.source,
                matched_by=pair.matched_by,
                enabled=pair.enabled,
                refs={
                    device_id: PlaylistRef(
                        playlist_id=ref.playlist_id,
                        path=ref.path,
                        name=ref.name,
                        duplicates=ref.duplicates,
                    )
                    for device_id, ref in pair.refs.items()
                },
                confidence=pair.confidence,
                master=pair.master,
            )
            for pair in config.pairs
        ),
    )


def from_playlist_pair(value: PlaylistPair) -> PlaylistPairConfig:
    """Convert one application pair back to the persisted schema."""
    return PlaylistPairConfig(
        id=value.id,
        name=value.name,
        source=value.source,
        matched_by=value.matched_by,
        enabled=value.enabled,
        refs={
            device_id: PlaylistRefConfig(
                playlist_id=ref.playlist_id,
                path=ref.path,
                name=ref.name,
                duplicates=ref.duplicates,
            )
            for device_id, ref in value.refs.items()
        },
        confidence=value.confidence,
        master=value.master,
    )


def from_playlist_pairs(value: PlaylistPairs) -> PlaylistPairsConfig:
    """Convert application pair values back to the persisted schema."""
    return PlaylistPairsConfig(
        schema_version=value.schema_version,
        pairs=tuple(from_playlist_pair(pair) for pair in value.pairs),
    )


def validate_playlist_pairs(config: AppConfig, playlist_pairs: PlaylistPairsConfig) -> None:
    """Check that playlist references use configured devices and platform paths."""
    by_id = {device.id: device for device in config.devices.items}
    for pair in playlist_pairs.pairs:
        unknown = set(pair.refs) - by_id.keys()
        if unknown:
            raise ConfigValidationError(
                f"playlist pair {pair.id!r} references unknown device ids: {', '.join(sorted(unknown))}"
            )
        for device_id, ref in pair.refs.items():
            descriptor = by_id[device_id]
            kind = DeviceKind(descriptor.kind)
            try:
                device_path(kind, ref.path)
            except DomainError as exc:
                raise ConfigValidationError(
                    f"playlist pair {pair.id!r}: path {ref.path!r} is not valid for device {device_id!r}"
                ) from exc


def sync_topology(config: AppConfig) -> SyncTopology:
    """Map the configured master device to the domain topology (ADR-0010)."""
    if config.devices.master == defaults.MASTER_BIDIRECTIONAL:
        return SyncTopology.BIDIRECTIONAL
    selected = next(device for device in config.devices.items if device.id == config.devices.master)
    return SyncTopology.MASTER_PC if selected.kind == "windows" else SyncTopology.MASTER_ANDROID


def effective_matching_rules(config: MatchingConfig) -> tuple[MatchRuleConfig, ...]:
    """Return enabled, positive-weight matching rules ordered by ascending priority."""
    return tuple(
        sorted(
            (rule for rule in config.rules if rule.enabled and rule.weight > 0),
            key=lambda rule: rule.priority,
        )
    )


def enabled_matching_rules(config: AppConfig) -> tuple[MatchRuleConfig, ...]:
    """Return enabled matching rules ordered by ascending priority."""
    return tuple(sorted((rule for rule in config.matching.rules if rule.enabled), key=lambda rule: rule.priority))


def _matching_rule_spec(rule: MatchRuleConfig) -> MatchingRuleSpec:
    if isinstance(rule, TagsRuleConfig):
        return TagsRuleSpec(
            id=rule.id,
            priority=rule.priority,
            weight=rule.weight,
            duration_tolerance_seconds=rule.duration_tolerance_seconds,
            fuzzy=rule.fuzzy,
            min_similarity=rule.min_similarity,
        )
    if isinstance(rule, FilenameRuleConfig):
        return FilenameRuleSpec(
            id=rule.id,
            priority=rule.priority,
            weight=rule.weight,
            case_sensitive=rule.case_sensitive,
            strip_extension=rule.strip_extension,
        )
    if isinstance(rule, FastHashRuleConfig):
        return FastHashRuleSpec(id=rule.id, priority=rule.priority, weight=rule.weight)
    if isinstance(rule, FullHashRuleConfig):
        return FullHashRuleSpec(id=rule.id, priority=rule.priority, weight=rule.weight)
    raise ConfigValidationError(f"unsupported matching rule type: {type(rule).__name__}")


def to_matching_settings(config: AppConfig) -> MatchingSettings:
    """Build the application matching contract from the YAML schema."""
    return MatchingSettings(
        rules=tuple(_matching_rule_spec(rule) for rule in effective_matching_rules(config.matching)),
        accept_score=config.matching.accept_score,
        fingerprint_payload=config.matching.model_dump(mode="json"),
    )


def to_deletion_planning_settings(config: AppConfig) -> DeletionPlanningSettings:
    """Build deletion planner settings from the YAML schema."""
    return DeletionPlanningSettings(
        policy=deletion_policy(config),
        matching_accept_score=config.matching.accept_score,
    )


def to_deletion_playlists_policy(config: DeletionConfig) -> DeletionPlaylistsPolicy:
    """Build the playlist purge policy used by deletion operations."""
    return DeletionPlaylistsPolicy(purge=config.playlists.purge, unsupported=config.playlists.unsupported)


def to_full_sync_settings(config: AppConfig) -> FullSyncSettings:
    """Build full-sync settings from the YAML schema."""
    full_sync = config.full_sync
    return FullSyncSettings(
        scope_policy=full_sync.scope_policy,
        missing_entries=full_sync.missing_entries,
        missing_playlists=full_sync.missing_playlists,
        playlists_create_missing=config.playlists.create_missing,
        deletion_playlists=to_deletion_playlists_policy(config.deletion),
    )


def _env_value(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name)
    if value is None or not value.strip():
        return None
    return value.strip()


def apply_env_overrides(config: AppConfig, env: Mapping[str, str]) -> AppConfig:
    """Return a copy of `config` with operational environment overrides applied."""
    data: dict[str, Any] = config.model_dump(mode="python")

    database_url = _env_value(env, defaults.ENV_DATABASE_URL)
    if database_url is not None:
        data["database"]["url"] = database_url

    android_serial = _env_value(env, defaults.ENV_ANDROID_SERIAL)
    if android_serial is not None:
        android_devices = [
            item for item in data["devices"]["items"] if item.get("kind") == "android" and item.get("enabled", True)
        ]
        if len(android_devices) != 1:
            raise ConfigValidationError(f"{defaults.ENV_ANDROID_SERIAL} requires exactly one enabled android device")
        android_devices[0]["serial"] = android_serial

    return validate_model(data, AppConfig, "environment overrides")


__all__ = [
    "AdbOptions",
    "ConfigFiles",
    "DatabaseOptions",
    "DeletionPolicy",
    "HashingPolicy",
    "LoggingOptions",
    "RuntimePaths",
    "adb_options",
    "apply_env_overrides",
    "build_domain_device",
    "catalog_extensions",
    "catalog_policy",
    "config_files",
    "conflict_device_id",
    "database_options",
    "domain_devices",
    "effective_matching_rules",
    "enabled_matching_rules",
    "from_playlist_pair",
    "from_playlist_pairs",
    "hashing_policy",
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
]


def deletion_policy(config: AppConfig) -> DeletionPolicy:
    """Resolve the new deletion section and the deprecated playlist alias."""
    deletion = config.deletion
    explicit_playlists = "playlists" in deletion.model_fields_set
    explicit_purge = explicit_playlists and "purge" in deletion.playlists.model_fields_set
    deprecated_alias = not explicit_purge and "auto_purge_on_delete" in config.playlists.model_fields_set
    purge = deletion.playlists.purge if explicit_purge else config.playlists.auto_purge_on_delete
    minimum = deletion.omni.matching_min_score
    accept = config.matching.accept_score
    if minimum is not None and accept is not None and minimum < accept:
        raise ConfigValidationError("deletion.omni.matching_min_score must not be lower than matching.accept_score")
    return DeletionPolicy(
        matched_copies=deletion.omni.matched_copies,
        matching_min_score=minimum,
        playlists_purge=purge,
        playlists_unsupported=deletion.playlists.unsupported,
        deprecated_alias=deprecated_alias,
    )
