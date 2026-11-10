"""Round-trip YAML writing with atomic replacement (ADR-0005, ADR-0025).

Only the requested branch is replaced. Comments and key order outside that
branch are preserved; comments inside the replaced branch are lost. A new file
is written to a temporary sibling and moved into place with `os.replace`, so a
failed write never leaves a partially written configuration.
"""

import contextlib
import hashlib
import os
import stat
import tempfile
from collections.abc import Mapping, MutableMapping, Sequence
from enum import Enum
from io import StringIO
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.error import YAMLError

from syncope.config.errors import (
    ConfigNotFoundError,
    ConfigReadError,
    ConfigValidationError,
    ConfigWriteError,
)


def _yaml() -> YAML:
    parser = YAML(typ="rt")
    parser.preserve_quotes = True
    parser.allow_unicode = True
    parser.width = 4096
    parser.default_flow_style = False
    parser.allow_duplicate_keys = False
    return parser


def _yaml_error(source: str, exc: YAMLError) -> ConfigReadError:
    mark = getattr(exc, "problem_mark", None)
    problem = getattr(exc, "problem", None) or str(exc)
    if mark is not None:
        return ConfigReadError(f"{source}: invalid YAML at line {mark.line + 1}, column {mark.column + 1}: {problem}")
    return ConfigReadError(f"{source}: invalid YAML: {problem}")


def parse_document(text: str, source: str) -> CommentedMap:
    """Parse YAML text and require a mapping at the document root."""
    try:
        document = _yaml().load(text)
    except YAMLError as exc:
        raise _yaml_error(source, exc) from exc
    if not isinstance(document, MutableMapping):
        raise ConfigValidationError(f"{source}: the document root must be a mapping")
    return cast(CommentedMap, document)


def read_document(path: Path) -> tuple[CommentedMap, bytes, str]:
    """Read a YAML file and return its round-trip document, raw bytes and SHA-256."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError as exc:
        raise ConfigNotFoundError(f"configuration file not found: {path}") from exc
    except OSError as exc:
        raise ConfigReadError(f"{path}: cannot read the configuration file: {exc}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigReadError(f"{path}: the configuration file must be UTF-8: {exc}") from exc
    document = parse_document(text, str(path))
    return document, raw, hashlib.sha256(raw).hexdigest()


def dump_document(document: CommentedMap) -> str:
    """Serialize a round-trip document to YAML text."""
    stream = StringIO()
    _yaml().dump(document, stream)
    return stream.getvalue()


def _to_yaml_value(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return _to_yaml_value(value.model_dump(mode="json"))
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {key: _to_yaml_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_yaml_value(item) for item in value]
    return value


def replace_section(document: CommentedMap, section: Sequence[str], value: Any) -> None:
    """Replace (or create) one nested branch of the document."""
    if not section:
        raise ConfigWriteError("the configuration section must not be empty")
    current: Any = document
    for key in section[:-1]:
        child = current.get(key)
        if not isinstance(child, MutableMapping):
            child = CommentedMap()
            current[key] = child
        current = child
    current[section[-1]] = _to_yaml_value(value)


def atomic_write(path: Path, text: str) -> None:
    """Write UTF-8 text to a temporary sibling and atomically replace `path`."""
    path = path.expanduser()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ConfigWriteError(f"{path}: cannot create the parent directory: {exc}") from exc

    descriptor, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    temp_path = Path(temp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == "posix" and path.exists():
            os.chmod(temp_path, stat.S_IMODE(path.stat().st_mode))
        os.replace(temp_path, path)
    except Exception as exc:
        with contextlib.suppress(OSError):
            temp_path.unlink()
        if isinstance(exc, OSError):
            raise ConfigWriteError(f"{path}: cannot write the configuration file: {exc}") from exc
        raise


__all__ = [
    "atomic_write",
    "dump_document",
    "parse_document",
    "read_document",
    "replace_section",
]
