"""Pydantic schemas for `config/config.yaml` (ADR-0005, ADR-0025).

Models are frozen, reject unknown keys and validate default values. Pydantic's
global strict mode is not enabled because it also affects enum handling;
explicit before-validators reject booleans for numeric fields and coerce only
real numbers, so `"4"` and `True` cannot silently become an `int`.
"""

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)
from sqlalchemy.engine import make_url

from syncope.application.settings.enums import MissingEntriesMode, MissingPlaylistsMode, ScopePolicy
from syncope.config import defaults
from syncope.domain.catalog.models import AndroidMetadataMode, TagMode
from syncope.domain.playlists.models import PlaylistFormat
from syncope.domain.sync.models import FileStructureMode
from syncope.domain.tracks.models import TrackFormat


class ConfigModel(BaseModel):
    """Base of every configuration schema."""

    model_config = ConfigDict(extra="forbid", frozen=True, validate_default=True)


class ConflictPolicy(StrEnum):
    """Reserved conflict resolution policy for future sync strategies.

    A device id is also accepted; the old `prefer_windows` / `prefer_android`
    values were removed (ADR-0028).
    """

    NEWEST = "newest"
    ASK = "ask"


class LogLevel(StrEnum):
    """Standard logging levels accepted by the configuration."""

    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


def _strict_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("must be an integer")
    return value


def _strict_float(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("must be a number")
    return float(value)


def _strict_bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("must be a boolean")
    return value


def _non_empty_str(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("must be a non-empty string")
    return value


def _schema_version_one(value: object) -> object:
    if isinstance(value, bool) or not isinstance(value, int) or value != 1:
        raise ValueError("schema_version must be 1")
    return value


StrictInt = Annotated[int, BeforeValidator(_strict_int)]
StrictFloat = Annotated[float, BeforeValidator(_strict_float)]
StrictBool = Annotated[bool, BeforeValidator(_strict_bool)]
NonEmptyStr = Annotated[str, BeforeValidator(_non_empty_str)]
PositiveInt = Annotated[StrictInt, Field(gt=0)]
NonNegativeInt = Annotated[StrictInt, Field(ge=0)]
PositiveFloat = Annotated[StrictFloat, Field(gt=0)]
NonNegativeFloat = Annotated[StrictFloat, Field(ge=0)]
SchemaVersion = Annotated[Literal[1], BeforeValidator(_schema_version_one)]


class PathsConfig(ConfigModel):
    """Filesystem locations owned by the application."""

    data: NonEmptyStr = defaults.DEFAULT_DATA_PATH
    cache: NonEmptyStr = defaults.DEFAULT_CACHE_PATH
    tmp: NonEmptyStr = defaults.DEFAULT_TMP_PATH
    logs: NonEmptyStr = defaults.DEFAULT_LOGS_PATH
    reports: NonEmptyStr = defaults.DEFAULT_REPORTS_PATH


class FilesConfig(ConfigModel):
    """Paths of the standalone pair files."""

    directory_pairs: NonEmptyStr = defaults.DEFAULT_DIRECTORY_PAIRS_PATH
    playlist_pairs: NonEmptyStr = defaults.DEFAULT_PLAYLIST_PAIRS_PATH


class DatabaseConfig(ConfigModel):
    """Database connection options; the URL is validated but not resolved here."""

    url: NonEmptyStr = defaults.DEFAULT_DATABASE_URL
    regex_timeout_seconds: PositiveFloat = defaults.DEFAULT_REGEX_TIMEOUT_SECONDS
    busy_timeout_seconds: PositiveFloat = defaults.DEFAULT_BUSY_TIMEOUT_SECONDS
    echo: StrictBool = False

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        try:
            make_url(value)
        except Exception as exc:
            raise ValueError("invalid database URL") from exc
        return value


class LoggingConfig(ConfigModel):
    """Application logging options."""

    level: LogLevel = LogLevel.INFO
    file: NonEmptyStr | None = defaults.DEFAULT_LOG_FILE
    max_bytes: PositiveInt = defaults.DEFAULT_LOG_MAX_BYTES
    backup_count: NonNegativeInt = defaults.DEFAULT_LOG_BACKUP_COUNT
    console: StrictBool = True


class I18nConfig(ConfigModel):
    """Localization options."""

    locale: Literal["ru", "en"] = "ru"
    fallback_locale: Literal["ru", "en"] = "en"


class TelegramConfig(ConfigModel):
    """Telegram UI options; the token itself lives in `.env`."""

    enabled: StrictBool = False
    allowed_user_ids: tuple[PositiveInt, ...] = ()
    polling_timeout_seconds: PositiveFloat = defaults.DEFAULT_TELEGRAM_POLLING_TIMEOUT_SECONDS
    progress_update_interval_seconds: PositiveFloat = defaults.DEFAULT_TELEGRAM_PROGRESS_INTERVAL_SECONDS

    @model_validator(mode="after")
    def _check_allowlist(self) -> Self:
        if len(self.allowed_user_ids) != len(set(self.allowed_user_ids)):
            raise ValueError("allowed_user_ids must be unique")
        if self.enabled and not self.allowed_user_ids:
            raise ValueError("allowed_user_ids must not be empty when telegram.enabled is true")
        return self


class WindowsDeviceConfig(ConfigModel):
    """Descriptor of a Windows storage node."""

    kind: Literal["windows"]
    id: NonEmptyStr
    name: NonEmptyStr
    enabled: StrictBool = True
    scan_workers: PositiveInt = defaults.DEFAULT_SCAN_WORKERS
    progress_interval_seconds: PositiveFloat = defaults.DEFAULT_SCAN_PROGRESS_INTERVAL_SECONDS


class AndroidDeviceConfig(ConfigModel):
    """Descriptor of an Android storage node; roots live in the pair file."""

    kind: Literal["android"]
    id: NonEmptyStr
    name: NonEmptyStr
    enabled: StrictBool = True
    serial: NonEmptyStr
    scan_workers: PositiveInt = defaults.DEFAULT_SCAN_WORKERS
    progress_interval_seconds: PositiveFloat = defaults.DEFAULT_SCAN_PROGRESS_INTERVAL_SECONDS


DeviceConfig = Annotated[
    WindowsDeviceConfig | AndroidDeviceConfig,
    Field(discriminator="kind"),
]


class DevicesConfig(ConfigModel):
    """Device descriptors and the synchronization topology.

    `master` is either a device id or `bidirectional`. With a device list this
    identifies the leading device unambiguously; its kind maps to the domain
    `SyncTopology`. `bidirectional` requires at least one enabled device of
    each kind. `conflict_policy` is `newest`, `ask` or an enabled configured
    device id; the old `prefer_*` values were removed (ADR-0028).
    """

    master: NonEmptyStr
    conflict_policy: NonEmptyStr = ConflictPolicy.NEWEST.value
    items: tuple[DeviceConfig, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_devices(self) -> Self:
        ids = [device.id for device in self.items]
        if len(ids) != len(set(ids)):
            raise ValueError("device ids must be unique")
        if defaults.MASTER_BIDIRECTIONAL in ids:
            raise ValueError(f"device id {defaults.MASTER_BIDIRECTIONAL!r} is reserved")
        enabled = [device for device in self.items if device.enabled]
        if not enabled:
            raise ValueError("at least one device must be enabled")
        if self.conflict_policy in ("prefer_windows", "prefer_android"):
            raise ValueError(f"conflict_policy {self.conflict_policy} was removed; use a configured device id")
        keywords = {policy.value for policy in ConflictPolicy}
        if self.conflict_policy not in keywords:
            selected = next((device for device in self.items if device.id == self.conflict_policy), None)
            if selected is None:
                raise ValueError(f"devices.conflict_policy {self.conflict_policy!r} is not a configured device id")
            if not selected.enabled:
                raise ValueError(f"devices.conflict_policy {self.conflict_policy!r} must be an enabled device")
        if self.master == defaults.MASTER_BIDIRECTIONAL:
            if not any(device.kind == "windows" for device in enabled):
                raise ValueError("devices.master=bidirectional requires an enabled windows device")
            if not any(device.kind == "android" for device in enabled):
                raise ValueError("devices.master=bidirectional requires an enabled android device")
            return self
        selected = next((device for device in self.items if device.id == self.master), None)
        if selected is None:
            raise ValueError(f"devices.master {self.master!r} is not a configured device id")
        if not selected.enabled:
            raise ValueError(f"devices.master {self.master!r} must be an enabled device")
        return self


class AdbConfig(ConfigModel):
    """ADB gateway connection options."""

    host: NonEmptyStr = defaults.DEFAULT_ADB_HOST
    port: Annotated[StrictInt, Field(ge=1, le=65535)] = defaults.DEFAULT_ADB_PORT
    connect_timeout_seconds: PositiveFloat = defaults.DEFAULT_ADB_CONNECT_TIMEOUT_SECONDS
    read_timeout_seconds: PositiveFloat = defaults.DEFAULT_ADB_READ_TIMEOUT_SECONDS
    write_timeout_seconds: PositiveFloat = defaults.DEFAULT_ADB_WRITE_TIMEOUT_SECONDS
    max_connections: PositiveInt = defaults.DEFAULT_ADB_MAX_CONNECTIONS


class FileStructureConfig(ConfigModel):
    """Target file layout (ADR-0010)."""

    mode: FileStructureMode = FileStructureMode.PRESERVE_TREE


class HashingConfig(ConfigModel):
    """Hashing sizes in kilobytes; `null` means hashing the whole file."""

    fast_hash_size_kb: PositiveInt | None = defaults.DEFAULT_FAST_HASH_SIZE_KB
    full_hash_enabled: StrictBool = defaults.DEFAULT_FULL_HASH_ENABLED
    concurrent_cache_workers: PositiveInt = defaults.DEFAULT_CONCURRENT_CACHE_WORKERS
    cache_slice_size_kb: PositiveInt = defaults.DEFAULT_CACHE_SLICE_SIZE_KB
    read_chunk_size_kb: PositiveInt = defaults.DEFAULT_READ_CHUNK_SIZE_KB


class MatchRuleBase(ConfigModel):
    """Common fields of every built-in matching rule."""

    id: NonEmptyStr
    enabled: StrictBool = True
    priority: NonNegativeInt
    weight: NonNegativeFloat = 1.0


class TagsRuleConfig(MatchRuleBase):
    """Tag-based matching rule."""

    kind: Literal["tags"]
    duration_tolerance_seconds: NonNegativeInt = 2
    fuzzy: StrictBool = True
    min_similarity: Annotated[StrictFloat, Field(ge=0, le=1)] = 0.9


class FilenameRuleConfig(MatchRuleBase):
    """Filename-based matching rule."""

    kind: Literal["filename"]
    case_sensitive: StrictBool = False
    strip_extension: StrictBool = True


class FastHashRuleConfig(MatchRuleBase):
    """Fast (partial) hash matching rule."""

    kind: Literal["fast_hash"]


class FullHashRuleConfig(MatchRuleBase):
    """Full hash matching rule."""

    kind: Literal["full_hash"]


MatchRuleConfig = Annotated[
    TagsRuleConfig | FilenameRuleConfig | FastHashRuleConfig | FullHashRuleConfig,
    Field(discriminator="kind"),
]

_RULE_ADAPTER: TypeAdapter[MatchRuleConfig] = TypeAdapter(MatchRuleConfig)


def _default_rules() -> tuple[MatchRuleConfig, ...]:
    return tuple(_RULE_ADAPTER.validate_python(rule) for rule in defaults.DEFAULT_MATCH_RULES)


class MatchingConfig(ConfigModel):
    """Matching pipeline options."""

    accept_score: Annotated[StrictFloat, Field(ge=0, le=1)] | None = None
    rules: tuple[MatchRuleConfig, ...] = Field(default_factory=_default_rules)

    @model_validator(mode="after")
    def _check_rules(self) -> Self:
        ids = [rule.id for rule in self.rules]
        if len(ids) != len(set(ids)):
            raise ValueError("matching rule ids must be unique")
        priorities = [rule.priority for rule in self.rules]
        if len(priorities) != len(set(priorities)):
            raise ValueError("matching rule priorities must be unique")
        return self


def _default_audio_formats() -> tuple[TrackFormat, ...]:
    return tuple(TrackFormat(extension) for extension in defaults.DEFAULT_AUDIO_EXTENSIONS)


def _default_playlist_formats() -> tuple[PlaylistFormat, ...]:
    return tuple(PlaylistFormat(extension) for extension in defaults.DEFAULT_PLAYLIST_EXTENSIONS)


def _normalize_extensions(value: object) -> object:
    if not isinstance(value, (list, tuple)):
        return value
    return tuple(item.strip().lower().lstrip(".") if isinstance(item, str) else item for item in value)


class CatalogConfig(ConfigModel):
    """Catalog ingestion limits and tag modes (ADR-0027, ADR-0028)."""

    batch_size: Annotated[StrictInt, Field(ge=1, le=100)] = defaults.DEFAULT_CATALOG_BATCH_SIZE
    max_cache_bytes: PositiveInt = defaults.DEFAULT_CATALOG_MAX_CACHE_BYTES
    max_file_bytes: PositiveInt = defaults.DEFAULT_CATALOG_MAX_FILE_BYTES
    tag_mode: TagMode = TagMode.NORMAL
    android_metadata_mode: AndroidMetadataMode = AndroidMetadataMode.FULL
    android_metadata_max_bytes: PositiveInt = defaults.DEFAULT_CATALOG_ANDROID_METADATA_MAX_BYTES
    android_metadata_chunk_bytes: PositiveInt = defaults.DEFAULT_CATALOG_ANDROID_METADATA_CHUNK_BYTES

    @model_validator(mode="after")
    def _check_limits(self) -> Self:
        if self.max_file_bytes > self.max_cache_bytes:
            raise ValueError("catalog.max_file_bytes must not exceed catalog.max_cache_bytes")
        if not (
            defaults.MIN_CATALOG_ANDROID_METADATA_CHUNK_BYTES
            <= self.android_metadata_chunk_bytes
            <= defaults.MAX_CATALOG_ANDROID_METADATA_CHUNK_BYTES
        ):
            raise ValueError("catalog.android_metadata_chunk_bytes must be between 64 KiB and 256 KiB")
        if self.android_metadata_chunk_bytes > self.android_metadata_max_bytes:
            raise ValueError("catalog.android_metadata_chunk_bytes must not exceed catalog.android_metadata_max_bytes")
        return self


class LibraryConfig(ConfigModel):
    """Recognized audio and playlist extensions plus catalog limits."""

    audio_extensions: tuple[TrackFormat, ...] = Field(default_factory=_default_audio_formats, min_length=1)
    playlist_extensions: tuple[PlaylistFormat, ...] = Field(default_factory=_default_playlist_formats, min_length=1)
    catalog: CatalogConfig = Field(default_factory=CatalogConfig)

    @field_validator("audio_extensions", "playlist_extensions", mode="before")
    @classmethod
    def _normalize(cls, value: object) -> object:
        return _normalize_extensions(value)


type PlaylistDuplicateMode = Literal["off", "report", "remove"]


class PlaylistsConfig(ConfigModel):
    """Playlist defaults."""

    format: PlaylistFormat = PlaylistFormat.M3U8
    encoding: Literal["utf-8"] = "utf-8"
    auto_purge_on_delete: StrictBool = True
    duplicates: PlaylistDuplicateMode = "off"
    create_missing: StrictBool = False
    missing_entries: MissingEntriesMode = MissingEntriesMode.OFF


class DeletionOmniConfig(ConfigModel):
    """OmniDelete matching and copy policy."""

    matched_copies: Literal["off", "accepted", "sha256"] = "sha256"
    matching_min_score: Annotated[StrictFloat, Field(ge=0, le=1)] | None = None


class DeletionPlaylistsConfig(ConfigModel):
    """M3U8 purge policy used only by deletion operations."""

    purge: StrictBool = True
    unsupported: Literal["block", "preserve"] = "block"


class DeletionConfig(ConfigModel):
    """Global explicit-deletion policy (ADR-0032)."""

    omni: DeletionOmniConfig = Field(default_factory=DeletionOmniConfig)
    playlists: DeletionPlaylistsConfig = Field(default_factory=DeletionPlaylistsConfig)


class FullSyncConfig(ConfigModel):
    """Optional full-sync policy; the default keeps deletions pair-scoped."""

    scope_policy: ScopePolicy = ScopePolicy.DEVICE
    missing_entries: MissingEntriesMode = MissingEntriesMode.OFF
    missing_playlists: MissingPlaylistsMode = MissingPlaylistsMode.KEEP


class AppConfig(ConfigModel):
    """Root schema of `config/config.yaml`."""

    schema_version: SchemaVersion
    paths: PathsConfig = Field(default_factory=PathsConfig)
    files: FilesConfig = Field(default_factory=FilesConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    i18n: I18nConfig = Field(default_factory=I18nConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    devices: DevicesConfig
    adb: AdbConfig = Field(default_factory=AdbConfig)
    file_structure: FileStructureConfig = Field(default_factory=FileStructureConfig)
    hashing: HashingConfig = Field(default_factory=HashingConfig)
    matching: MatchingConfig = Field(default_factory=MatchingConfig)
    library: LibraryConfig = Field(default_factory=LibraryConfig)
    playlists: PlaylistsConfig = Field(default_factory=PlaylistsConfig)
    deletion: DeletionConfig = Field(default_factory=DeletionConfig)
    full_sync: FullSyncConfig = Field(default_factory=FullSyncConfig)

    @model_validator(mode="after")
    def _check_partial_android_metadata(self) -> Self:
        if (
            self.library.catalog.android_metadata_mode is AndroidMetadataMode.PARTIAL
            and self.hashing.fast_hash_size_kb is None
        ):
            raise ValueError(
                "library.catalog.android_metadata_mode=partial requires a finite hashing.fast_hash_size_kb"
            )
        return self


__all__ = [
    "AdbConfig",
    "AndroidDeviceConfig",
    "AppConfig",
    "CatalogConfig",
    "ConfigModel",
    "ConflictPolicy",
    "DatabaseConfig",
    "DeletionConfig",
    "DeletionOmniConfig",
    "DeletionPlaylistsConfig",
    "DeviceConfig",
    "DevicesConfig",
    "FastHashRuleConfig",
    "FileStructureConfig",
    "FilenameRuleConfig",
    "FilesConfig",
    "FullHashRuleConfig",
    "FullSyncConfig",
    "HashingConfig",
    "I18nConfig",
    "LibraryConfig",
    "LogLevel",
    "LoggingConfig",
    "MatchRuleBase",
    "MatchRuleConfig",
    "MatchingConfig",
    "MissingEntriesMode",
    "MissingPlaylistsMode",
    "PathsConfig",
    "PlaylistsConfig",
    "SchemaVersion",
    "ScopePolicy",
    "TagsRuleConfig",
    "TelegramConfig",
    "WindowsDeviceConfig",
]
