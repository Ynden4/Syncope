"""Default values for the configuration layer (ADR-0025).

The module intentionally contains plain data only: importing pydantic models
here would create a cycle because `models.py` uses these defaults.
"""

from typing import Final

from syncope.application.settings.enums import MASTER_BIDIRECTIONAL

SCHEMA_VERSION: Final = 1

DEFAULT_CONFIG_PATH: Final = "config/config.yaml"
DEFAULT_DIRECTORY_PAIRS_PATH: Final = "config/directory_pairs.yaml"
DEFAULT_PLAYLIST_PAIRS_PATH: Final = "config/playlist_pairs.yaml"

CONFIG_EXAMPLE_PATH: Final = "config/config.example.yaml"
DIRECTORY_PAIRS_EXAMPLE_PATH: Final = "config/directory_pairs.example.yaml"
PLAYLIST_PAIRS_EXAMPLE_PATH: Final = "config/playlist_pairs.example.yaml"

ENV_CONFIG: Final = "SYNCOPE_CONFIG"
ENV_DIRECTORY_PAIRS: Final = "SYNCOPE_DIRECTORY_PAIRS"
ENV_PLAYLIST_PAIRS: Final = "SYNCOPE_PLAYLIST_PAIRS"
ENV_DATABASE_URL: Final = "SYNCOPE_DATABASE_URL"
ENV_ANDROID_SERIAL: Final = "SYNCOPE_ANDROID_SERIAL"
ENV_TELEGRAM_TOKEN: Final = "SYNCOPE_TELEGRAM_TOKEN"

DEFAULT_DATABASE_URL: Final = "sqlite+aiosqlite:///data/syncope.sqlite3"
DEFAULT_REGEX_TIMEOUT_SECONDS: Final = 2.0
DEFAULT_BUSY_TIMEOUT_SECONDS: Final = 30.0

DEFAULT_DATA_PATH: Final = "data"
DEFAULT_CACHE_PATH: Final = "data/cache"
DEFAULT_TMP_PATH: Final = "data/tmp"
DEFAULT_LOGS_PATH: Final = "data/logs"
DEFAULT_REPORTS_PATH: Final = "data/reports"

DEFAULT_LOG_FILE: Final = "data/logs/syncope.log"
DEFAULT_LOG_MAX_BYTES: Final = 10 * 1024 * 1024
DEFAULT_LOG_BACKUP_COUNT: Final = 5

DEFAULT_TELEGRAM_POLLING_TIMEOUT_SECONDS: Final = 30.0
DEFAULT_TELEGRAM_PROGRESS_INTERVAL_SECONDS: Final = 5.0

DEFAULT_SCAN_WORKERS: Final = 4
DEFAULT_SCAN_PROGRESS_INTERVAL_SECONDS: Final = 0.1

DEFAULT_ADB_HOST: Final = "127.0.0.1"
DEFAULT_ADB_PORT: Final = 5037
DEFAULT_ADB_CONNECT_TIMEOUT_SECONDS: Final = 10.0
DEFAULT_ADB_READ_TIMEOUT_SECONDS: Final = 60.0
DEFAULT_ADB_WRITE_TIMEOUT_SECONDS: Final = 60.0
DEFAULT_ADB_MAX_CONNECTIONS: Final = 4

DEFAULT_FAST_HASH_SIZE_KB: Final = 256
DEFAULT_FULL_HASH_ENABLED: Final = False
DEFAULT_CONCURRENT_CACHE_WORKERS: Final = 4
DEFAULT_CACHE_SLICE_SIZE_KB: Final = 1024
DEFAULT_READ_CHUNK_SIZE_KB: Final = 1024

DEFAULT_CATALOG_BATCH_SIZE: Final = 100
DEFAULT_CATALOG_MAX_CACHE_BYTES: Final = 10 * 1024 * 1024 * 1024
DEFAULT_CATALOG_MAX_FILE_BYTES: Final = 4 * 1024 * 1024 * 1024
DEFAULT_CATALOG_TAG_MODE: Final = "normal"
DEFAULT_CATALOG_ANDROID_METADATA_MODE: Final = "full"
DEFAULT_CATALOG_ANDROID_METADATA_MAX_BYTES: Final = 8 * 1024 * 1024
DEFAULT_CATALOG_ANDROID_METADATA_CHUNK_BYTES: Final = 128 * 1024
MIN_CATALOG_ANDROID_METADATA_CHUNK_BYTES: Final = 64 * 1024
MAX_CATALOG_ANDROID_METADATA_CHUNK_BYTES: Final = 256 * 1024

DEFAULT_AUDIO_EXTENSIONS: Final = (
    "mp3",
    "flac",
    "opus",
    "aac",
    "ogg",
    "oga",
    "wav",
    "aiff",
    "dsd",
    "alac",
    "ape",
    "m4a",
    "m4b",
    "m4r",
)
DEFAULT_PLAYLIST_EXTENSIONS: Final = ("m3u8", "m3u")

DEFAULT_PLAYLIST_FORMAT: Final = "m3u8"
DEFAULT_PLAYLIST_ENCODING: Final = "utf-8"

# Plain dictionaries validated by `MatchingConfig` into a discriminated union.
DEFAULT_MATCH_RULES: Final[tuple[dict[str, object], ...]] = (
    {
        "id": "tags",
        "kind": "tags",
        "enabled": True,
        "priority": 10,
        "weight": 1.0,
        "duration_tolerance_seconds": 2,
        "fuzzy": True,
        "min_similarity": 0.9,
    },
    {
        "id": "filename",
        "kind": "filename",
        "enabled": True,
        "priority": 20,
        "weight": 0.5,
        "case_sensitive": False,
        "strip_extension": True,
    },
    {
        "id": "fast_hash",
        "kind": "fast_hash",
        "enabled": True,
        "priority": 30,
        "weight": 2.0,
    },
    {
        "id": "full_hash",
        "kind": "full_hash",
        "enabled": False,
        "priority": 40,
        "weight": 3.0,
    },
)

__all__ = [
    "CONFIG_EXAMPLE_PATH",
    "DEFAULT_ADB_CONNECT_TIMEOUT_SECONDS",
    "DEFAULT_ADB_HOST",
    "DEFAULT_ADB_MAX_CONNECTIONS",
    "DEFAULT_ADB_PORT",
    "DEFAULT_ADB_READ_TIMEOUT_SECONDS",
    "DEFAULT_ADB_WRITE_TIMEOUT_SECONDS",
    "DEFAULT_AUDIO_EXTENSIONS",
    "DEFAULT_BUSY_TIMEOUT_SECONDS",
    "DEFAULT_CACHE_PATH",
    "DEFAULT_CACHE_SLICE_SIZE_KB",
    "DEFAULT_CATALOG_ANDROID_METADATA_CHUNK_BYTES",
    "DEFAULT_CATALOG_ANDROID_METADATA_MAX_BYTES",
    "DEFAULT_CATALOG_ANDROID_METADATA_MODE",
    "DEFAULT_CATALOG_BATCH_SIZE",
    "DEFAULT_CATALOG_MAX_CACHE_BYTES",
    "DEFAULT_CATALOG_MAX_FILE_BYTES",
    "DEFAULT_CATALOG_TAG_MODE",
    "DEFAULT_CONCURRENT_CACHE_WORKERS",
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_DATABASE_URL",
    "DEFAULT_DATA_PATH",
    "DEFAULT_DIRECTORY_PAIRS_PATH",
    "DEFAULT_FAST_HASH_SIZE_KB",
    "DEFAULT_FULL_HASH_ENABLED",
    "DEFAULT_LOGS_PATH",
    "DEFAULT_LOG_BACKUP_COUNT",
    "DEFAULT_LOG_FILE",
    "DEFAULT_LOG_MAX_BYTES",
    "DEFAULT_MATCH_RULES",
    "DEFAULT_PLAYLIST_ENCODING",
    "DEFAULT_PLAYLIST_EXTENSIONS",
    "DEFAULT_PLAYLIST_FORMAT",
    "DEFAULT_PLAYLIST_PAIRS_PATH",
    "DEFAULT_READ_CHUNK_SIZE_KB",
    "DEFAULT_REGEX_TIMEOUT_SECONDS",
    "DEFAULT_REPORTS_PATH",
    "DEFAULT_SCAN_PROGRESS_INTERVAL_SECONDS",
    "DEFAULT_SCAN_WORKERS",
    "DEFAULT_TELEGRAM_POLLING_TIMEOUT_SECONDS",
    "DEFAULT_TELEGRAM_PROGRESS_INTERVAL_SECONDS",
    "DEFAULT_TMP_PATH",
    "DIRECTORY_PAIRS_EXAMPLE_PATH",
    "ENV_ANDROID_SERIAL",
    "ENV_CONFIG",
    "ENV_DATABASE_URL",
    "ENV_DIRECTORY_PAIRS",
    "ENV_PLAYLIST_PAIRS",
    "ENV_TELEGRAM_TOKEN",
    "MASTER_BIDIRECTIONAL",
    "MAX_CATALOG_ANDROID_METADATA_CHUNK_BYTES",
    "MIN_CATALOG_ANDROID_METADATA_CHUNK_BYTES",
    "PLAYLIST_PAIRS_EXAMPLE_PATH",
    "SCHEMA_VERSION",
]
