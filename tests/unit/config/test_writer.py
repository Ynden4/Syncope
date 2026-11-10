"""Round-trip branch replacement and atomic writes."""

import hashlib
from pathlib import Path

import pytest

from syncope.config.errors import ConfigWriteError
from syncope.config.writer import (
    atomic_write,
    dump_document,
    parse_document,
    read_document,
    replace_section,
)
from unit.config.helpers import write_text

YAML_TEXT = """# top comment
schema_version: 1
logging:
  level: INFO          # inside the replaced branch
devices:
  # devices comment
  master: windows
  windows:
    id: pc
    name: PC
"""


def test_read_document_returns_hash(tmp_path: Path) -> None:
    path = write_text(tmp_path / "config.yaml", YAML_TEXT)
    document, raw, digest = read_document(path)
    assert document["schema_version"] == 1
    assert raw == path.read_bytes()
    assert digest == hashlib.sha256(raw).hexdigest()


def test_replace_section_preserves_outside_comments_and_order(tmp_path: Path) -> None:
    path = write_text(tmp_path / "config.yaml", YAML_TEXT)
    document, _raw, _digest = read_document(path)

    replace_section(document, ("logging",), {"level": "DEBUG", "console": False})
    text = dump_document(document)

    assert "# top comment" in text
    assert "# devices comment" in text
    assert "# inside the replaced branch" not in text
    assert text.index("schema_version") < text.index("logging") < text.index("devices")
    assert "level: DEBUG" in text


def test_replace_section_creates_missing_intermediate_mappings() -> None:
    document = parse_document("schema_version: 1\n", "test")
    replace_section(document, ("paths", "data"), "custom")
    text = dump_document(document)
    parsed = parse_document(text, "test")
    assert parsed["paths"] == {"data": "custom"}


def test_dump_is_reparsable() -> None:
    document = parse_document(YAML_TEXT, "test")
    replace_section(document, ("devices", "windows"), {"id": "pc", "name": "New"})
    text = dump_document(document)
    parsed = parse_document(text, "test")
    assert parsed["devices"]["windows"]["name"] == "New"


def test_atomic_write_replaces_content(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    atomic_write(path, "schema_version: 1\n")
    assert path.read_text(encoding="utf-8") == "schema_version: 1\n"
    assert not list(tmp_path.glob(".config.yaml.*.tmp"))


def test_atomic_write_failure_keeps_original_and_removes_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_text(tmp_path / "config.yaml", "original: true\n")

    def fail_replace(source: object, destination: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr("syncope.config.writer.os.replace", fail_replace)

    with pytest.raises(ConfigWriteError):
        atomic_write(path, "changed: true\n")

    assert path.read_text(encoding="utf-8") == "original: true\n"
    assert not list(tmp_path.glob(".config.yaml.*.tmp"))
