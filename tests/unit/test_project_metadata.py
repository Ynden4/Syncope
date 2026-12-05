"""MVP documentation and packaging contracts."""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _project() -> dict[str, object]:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def test_license_file_is_mit() -> None:
    text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert text.startswith("MIT License\n\n")
    assert "Copyright (c) 2026 Ynden4" in text
    assert 'THE SOFTWARE IS PROVIDED "AS IS"' in text


def test_package_metadata_exposes_mit_and_console_script() -> None:
    project = _project()
    assert project["version"] == "0.1.0"
    assert project["readme"] == "README.md"
    assert project["license"] == "MIT"
    assert project["license-files"] == ["LICENSE"]
    assert project["authors"] == [{"name": "Ynden4"}]
    assert project["scripts"] == {"syncope": "syncope.main:main"}
    assert (ROOT / "src" / "syncope" / "py.typed").is_file()


def _headings(text: str) -> list[str]:
    headings: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence and line.startswith("#"):
            headings.append(line)
    return headings


EN_HEADINGS = [
    "# Syncope",
    "## Key ideas",
    "## Tech stack",
    "## Project layout",
    "## Installation",
    "## Configuration",
    "## Foreground CLI",
    "### Playlist sync",
    "### Catalog sync",
    "### Explicit deletion",
    "### Full sync",
    "## Android setup",
    "## Development",
    "## Documentation",
    "## License",
]
RU_HEADINGS = [
    "# Syncope",
    "## Ключевые идеи",
    "## Технологический стек",
    "## Структура проекта",
    "## Установка",
    "## Конфигурация",
    "## Foreground CLI",
    "### Синхронизация плейлистов",
    "### Синхронизация каталога",
    "### Явное удаление",
    "### Полная синхронизация",
    "## Подключение Android",
    "## Разработка",
    "## Документация",
    "## Лицензия",
]


def test_readmes_share_mvp_structure_and_mit_license() -> None:
    en = (ROOT / "README.md").read_text(encoding="utf-8")
    ru = (ROOT / "README.ru.md").read_text(encoding="utf-8")
    assert _headings(en) == EN_HEADINGS
    assert _headings(ru) == RU_HEADINGS
    assert "**Status:** MVP (CLI)" in en
    assert "**Статус:** MVP (CLI)" in ru
    for text, stale in ((en, "No license has been selected"), (ru, "Лицензия пока не выбрана")):
        assert stale not in text
        assert "[LICENSE](LICENSE)" in text
        assert "MIT" in text
    assert "logging" in en
    assert "логирован" in ru


def test_example_config_uses_only_deletion_purge_policy() -> None:
    text = (ROOT / "config" / "config.example.yaml").read_text(encoding="utf-8")
    assert "auto_purge_on_delete" not in text
    assert "purge: true" in text
