"""Typed YAML configuration stores with atomic branch updates.

`YamlConfigStore[T]` owns loading, reloading and branch replacement for one
file. Writes are serialized by an `asyncio.Lock` inside the process and guarded
by an optimistic SHA-256 check across processes: if the file changed after it
was loaded, `update_section()` raises `ConfigConflictError` without touching
the file.
"""

import asyncio
import hashlib
import logging
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from ruamel.yaml.comments import CommentedMap

from syncope.config import defaults
from syncope.config.converters import ConfigFiles, apply_env_overrides, config_files
from syncope.config.errors import (
    ConfigConflictError,
    ConfigError,
    ConfigNotFoundError,
)
from syncope.config.loader import infer_base_dir, read_yaml_model, resolve_config_path, validate_model
from syncope.config.models import AppConfig
from syncope.config.pairs import DirectoryPairsConfig
from syncope.config.writer import (
    atomic_write,
    dump_document,
    parse_document,
    read_document,
    replace_section,
)

type Subscriber[T] = Callable[[T], Awaitable[None]]

logger = logging.getLogger(__name__)


def _env_value(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name)
    if value is None or not value.strip():
        return None
    return value.strip()


class YamlConfigStore[T: BaseModel]:
    """Load, validate and atomically update one YAML configuration file."""

    _allow_missing_file = False

    def __init__(
        self,
        path: str | Path,
        model: type[T],
        *,
        base_dir: Path | None = None,
        example_hint: str | None = None,
    ) -> None:
        self._path = resolve_config_path(path, base_dir)
        self._model = model
        self._base_dir = (
            base_dir.expanduser().resolve(strict=False) if base_dir is not None else infer_base_dir(self._path)
        )
        self._example_hint = example_hint
        self._lock = asyncio.Lock()
        self._current: T | None = None
        self._version = 0
        self._hash: str | None = None
        self._subscribers: list[Subscriber[T]] = []

    @property
    def path(self) -> Path:
        """Resolved path of the file managed by this store."""
        return self._path

    @property
    def version(self) -> int:
        """Number of successful loads and updates applied by this store."""
        return self._version

    @property
    def current(self) -> T:
        """Last successfully loaded or written configuration."""
        if self._current is None:
            raise ConfigError(f"{self._path}: the configuration is not loaded yet")
        return self._current

    def subscribe(self, callback: Subscriber[T]) -> None:
        """Register a callback invoked after every successful state change."""
        if callback not in self._subscribers:
            self._subscribers.append(callback)

    def unsubscribe(self, callback: Subscriber[T]) -> None:
        """Remove a previously registered callback."""
        if callback in self._subscribers:
            self._subscribers.remove(callback)

    def _read(self) -> tuple[T, str]:
        return read_yaml_model(
            self._path,
            self._model,
            base_dir=self._base_dir,
            example_hint=self._example_hint,
        )

    async def load(self) -> T:
        """Read, validate and publish the file contents."""
        async with self._lock:
            value, digest = await asyncio.to_thread(self._read)
            self._current = value
            self._hash = digest
            self._version += 1
            subscribers = list(self._subscribers)
        await self._notify(subscribers, value)
        return value

    async def reload(self) -> T:
        """Re-read the file; an invalid file leaves the previous state intact."""
        return await self.load()

    def _read_for_update(self) -> CommentedMap:
        try:
            document, _raw, digest = read_document(self._path)
        except ConfigNotFoundError as exc:
            if self._allow_missing_file and self._hash is None:
                return CommentedMap({"schema_version": defaults.SCHEMA_VERSION})
            raise ConfigConflictError(
                f"{self._path}: the configuration file was removed after loading; reload and retry"
            ) from exc
        if self._hash is None:
            raise ConfigConflictError(f"{self._path}: the configuration file appeared after loading; reload and retry")
        if digest != self._hash:
            raise ConfigConflictError(f"{self._path}: the configuration file changed on disk; reload and retry")
        return document

    async def _update_section_locked(self, section: Sequence[str], value: Any) -> T:
        """Replace one branch while the caller holds `_lock`; no notification."""
        if self._current is None:
            raise ConfigError(f"{self._path}: load() must be called before update_section()")
        document = await asyncio.to_thread(self._read_for_update)
        replace_section(document, section, value)
        text = dump_document(document)
        parsed = parse_document(text, str(self._path))
        updated = validate_model(parsed, self._model, str(self._path))
        await asyncio.to_thread(atomic_write, self._path, text)
        self._current = updated
        self._hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        self._version += 1
        return updated

    async def update_section(self, section: Sequence[str], value: Any) -> T:
        """Atomically replace one branch, validate the result and publish it."""
        async with self._lock:
            updated = await self._update_section_locked(section, value)
            subscribers = list(self._subscribers)
        await self._notify(subscribers, updated)
        return updated

    async def _notify(self, subscribers: Sequence[Subscriber[T]], value: T) -> None:
        for callback in subscribers:
            try:
                await callback(value)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("configuration subscriber failed for %s", self._path)


class ConfigStore(YamlConfigStore[AppConfig]):
    """Main `config/config.yaml` store with runtime environment overrides."""

    def __init__(
        self,
        path: str | Path,
        *,
        base_dir: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(
            path,
            AppConfig,
            base_dir=base_dir,
            example_hint=defaults.CONFIG_EXAMPLE_PATH,
        )
        self._env = env

    @property
    def runtime(self) -> AppConfig:
        """Configuration copy with `SYNCOPE_DATABASE_URL`/`SYNCOPE_ANDROID_SERIAL` applied."""
        environment = self._env if self._env is not None else os.environ
        return apply_env_overrides(self.current, environment)

    def config_files(self, base_dir: Path | None = None) -> ConfigFiles:
        """Resolved paths of the pair files, honoring their environment overrides."""
        directory = self._base_dir if base_dir is None else base_dir.expanduser().resolve(strict=False)
        resolved = config_files(self.current, directory)
        environment = self._env if self._env is not None else os.environ
        directory_override = _env_value(environment, defaults.ENV_DIRECTORY_PAIRS)
        playlist_override = _env_value(environment, defaults.ENV_PLAYLIST_PAIRS)
        return ConfigFiles(
            directory_pairs=(
                resolve_config_path(directory_override, directory)
                if directory_override is not None
                else resolved.directory_pairs
            ),
            playlist_pairs=(
                resolve_config_path(playlist_override, directory)
                if playlist_override is not None
                else resolved.playlist_pairs
            ),
        )


class DirectoryPairsStore(YamlConfigStore[DirectoryPairsConfig]):
    """Store for the mandatory `config/directory_pairs.yaml` file."""

    def __init__(self, path: str | Path, *, base_dir: Path | None = None) -> None:
        super().__init__(
            path,
            DirectoryPairsConfig,
            base_dir=base_dir,
            example_hint=defaults.DIRECTORY_PAIRS_EXAMPLE_PATH,
        )


__all__ = [
    "ConfigStore",
    "DirectoryPairsStore",
    "YamlConfigStore",
]
