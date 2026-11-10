"""YAML loading and schema validation for the configuration layer.

Files are read as UTF-8 with a round-trip parser (duplicate keys are rejected)
and validated by pydantic. Every failure is translated into a configuration
error with a human-readable location; pydantic `input` values are never
included, so secrets cannot leak through diagnostics.
"""

import os
from collections.abc import Mapping
from pathlib import Path

from pydantic import BaseModel, ValidationError

from syncope.config import defaults
from syncope.config.errors import (
    ConfigNotFoundError,
    ConfigValidationError,
)
from syncope.config.models import AppConfig
from syncope.config.pairs import DirectoryPairsConfig, PlaylistPairsConfig
from syncope.config.writer import read_document


def default_base_dir(env: Mapping[str, str] | None = None, *, base_dir: Path | None = None) -> Path:
    """Return the base directory used to resolve relative configuration paths."""
    if base_dir is not None:
        return base_dir.expanduser().resolve(strict=False)
    return Path.cwd()


def infer_base_dir(path: Path) -> Path:
    """Infer the project root from `<root>/config/<file>.yaml`, otherwise the file parent."""
    parent = path.parent
    if parent.name == "config":
        return parent.parent
    return parent


def resolve_config_path(path: str | Path, base_dir: Path | None = None) -> Path:
    """Resolve a configuration file path; relative paths use `base_dir` or the CWD."""
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = (base_dir if base_dir is not None else Path.cwd()) / candidate
    return candidate.resolve(strict=False)


def _env_value(env: Mapping[str, str] | None, name: str) -> str | None:
    value = env.get(name) if env is not None else os.environ.get(name)
    if value is None or not value.strip():
        return None
    return value.strip()


def _default_file_path(
    env: Mapping[str, str] | None,
    env_name: str,
    default_relative: str,
    base_dir: Path | None,
) -> Path:
    root = default_base_dir(env, base_dir=base_dir)
    value = _env_value(env, env_name)
    if value is None:
        return (root / default_relative).resolve(strict=False)
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    return candidate.resolve(strict=False)


def default_config_path(env: Mapping[str, str] | None = None, *, base_dir: Path | None = None) -> Path:
    """Default main config path, honoring `SYNCOPE_CONFIG`."""
    return _default_file_path(env, defaults.ENV_CONFIG, defaults.DEFAULT_CONFIG_PATH, base_dir)


def default_directory_pairs_path(env: Mapping[str, str] | None = None, *, base_dir: Path | None = None) -> Path:
    """Default directory-pairs path, honoring `SYNCOPE_DIRECTORY_PAIRS`."""
    return _default_file_path(env, defaults.ENV_DIRECTORY_PAIRS, defaults.DEFAULT_DIRECTORY_PAIRS_PATH, base_dir)


def default_playlist_pairs_path(env: Mapping[str, str] | None = None, *, base_dir: Path | None = None) -> Path:
    """Default playlist-pairs path, honoring `SYNCOPE_PLAYLIST_PAIRS`."""
    return _default_file_path(env, defaults.ENV_PLAYLIST_PAIRS, defaults.DEFAULT_PLAYLIST_PAIRS_PATH, base_dir)


def _format_validation_error(source: str, exc: ValidationError) -> ConfigValidationError:
    errors: list[str] = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"])
        message = error["msg"]
        kind = error["type"]
        errors.append(f"{location}: {message} ({kind})" if location else f"{message} ({kind})")
    return ConfigValidationError(f"{source}: invalid configuration", errors)


def validate_model[T: BaseModel](data: object, model: type[T], source: str) -> T:
    """Validate a parsed YAML mapping with `model` and translate pydantic errors."""
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise _format_validation_error(source, exc) from exc


def read_yaml_model[T: BaseModel](
    path: str | Path,
    model: type[T],
    *,
    base_dir: Path | None = None,
    example_hint: str | None = None,
) -> tuple[T, str]:
    """Read and validate a YAML file, returning the model and the raw file SHA-256."""
    resolved = resolve_config_path(path, base_dir)
    try:
        document, _raw, digest = read_document(resolved)
    except ConfigNotFoundError as exc:
        message = str(exc)
        if example_hint:
            message = f"{message}. Copy {example_hint} to {resolved.name} first."
        raise ConfigNotFoundError(message) from exc
    return validate_model(document, model, str(resolved)), digest


def load_yaml_model[T: BaseModel](
    path: str | Path,
    model: type[T],
    *,
    base_dir: Path | None = None,
    example_hint: str | None = None,
) -> T:
    """Read, validate and return a YAML configuration model."""
    value, _digest = read_yaml_model(path, model, base_dir=base_dir, example_hint=example_hint)
    return value


def load_config(path: str | Path, *, base_dir: Path | None = None) -> AppConfig:
    """Load and validate `config/config.yaml`."""
    return load_yaml_model(path, AppConfig, base_dir=base_dir, example_hint=defaults.CONFIG_EXAMPLE_PATH)


def load_directory_pairs(path: str | Path, *, base_dir: Path | None = None) -> DirectoryPairsConfig:
    """Load and validate `config/directory_pairs.yaml`."""
    return load_yaml_model(
        path,
        DirectoryPairsConfig,
        base_dir=base_dir,
        example_hint=defaults.DIRECTORY_PAIRS_EXAMPLE_PATH,
    )


def load_playlist_pairs(path: str | Path, *, base_dir: Path | None = None) -> PlaylistPairsConfig:
    """Load and validate `config/playlist_pairs.yaml`."""
    return load_yaml_model(
        path,
        PlaylistPairsConfig,
        base_dir=base_dir,
        example_hint=defaults.PLAYLIST_PAIRS_EXAMPLE_PATH,
    )


__all__ = [
    "default_base_dir",
    "default_config_path",
    "default_directory_pairs_path",
    "default_playlist_pairs_path",
    "infer_base_dir",
    "load_config",
    "load_directory_pairs",
    "load_playlist_pairs",
    "load_yaml_model",
    "read_yaml_model",
    "resolve_config_path",
    "validate_model",
]
