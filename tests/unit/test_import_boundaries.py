"""Staged import-boundary contract for application modules.

Application code must not depend on the YAML configuration layer. The
allowlist shrinks with each configuration milestone and is empty after M2b2.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

_APPLICATION_ROOT = Path(__file__).resolve().parents[2] / "src" / "syncope" / "application"

_ALLOWED: dict[str, set[str]] = {}


def _application_modules() -> list[Path]:
    return sorted(_APPLICATION_ROOT.rglob("*.py"))


def _config_imports(path: Path) -> list[tuple[int, str, tuple[str, ...]]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[int, str, tuple[str, ...]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            if node.module == "syncope.config" or node.module.startswith("syncope.config."):
                found.append((node.lineno, node.module, tuple(alias.name for alias in node.names)))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "syncope.config" or alias.name.startswith("syncope.config."):
                    found.append((node.lineno, alias.name, ()))
    return found


def test_application_does_not_import_config_converters_or_defaults() -> None:
    forbidden = ("syncope.config.converters", "syncope.config.defaults")
    violations = [
        f"{path.relative_to(_APPLICATION_ROOT.parents[2])}:{line}: {module}"
        for path in _application_modules()
        for line, module, _names in _config_imports(path)
        if module in forbidden
    ]
    assert violations == []


def test_application_config_imports_match_the_staged_allowlist() -> None:
    violations: list[str] = []
    for path in _application_modules():
        relative = path.relative_to(_APPLICATION_ROOT.parents[2])
        for line, module, names in _config_imports(path):
            allowed = _ALLOWED.get(module)
            if allowed is None:
                violations.append(f"{relative}:{line}: module {module!r} is not allowed")
                continue
            unexpected = sorted(set(names) - allowed)
            if unexpected:
                violations.append(f"{relative}:{line}: names {unexpected} are not allowed from {module!r}")
    assert violations == []


def test_application_settings_package_has_no_config_dependency() -> None:
    settings_root = _APPLICATION_ROOT / "settings"
    offenders = [
        str(path.relative_to(settings_root)) for path in sorted(settings_root.rglob("*.py")) if _config_imports(path)
    ]
    assert offenders == []


def _layer_imports(path: Path, layers: tuple[str, ...]) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        modules: list[str] = []
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            modules = [node.module]
        elif isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        for module in modules:
            if any(module == layer or module.startswith(f"{layer}.") for layer in layers):
                found.append((node.lineno, module))
    return found


def test_application_has_no_config_db_or_infra_dependency() -> None:
    violations = [
        f"{path.relative_to(_APPLICATION_ROOT.parents[2])}:{line}: {module}"
        for path in _application_modules()
        for line, module in _layer_imports(path, ("syncope.config", "syncope.db", "syncope.infra"))
    ]
    assert violations == []


_FORBIDDEN_DB_IMPORTS = (
    "syncope.application.catalog_sync.executor",
    "syncope.application.catalog_sync.planner",
    "syncope.application.catalog_sync.service",
    "syncope.application.catalog_sync.task_executor",
    "syncope.application.deletion.planner",
    "syncope.application.deletion.service",
    "syncope.application.full_sync.orchestrator",
    "syncope.application.full_sync.planner",
    "syncope.application.full_sync.service",
    "syncope.application.matching.service",
    "syncope.application.playlists.sync.executor",
    "syncope.application.playlists.sync.planner",
    "syncope.application.playlists.sync.service",
    "syncope.application.playlists.sync.writer",
)


def test_db_does_not_import_application_orchestration() -> None:
    db_root = _APPLICATION_ROOT.parents[1] / "db"
    violations = [
        f"{path.relative_to(db_root)}:{line}: {module}"
        for path in sorted(db_root.rglob("*.py"))
        for line, module in _layer_imports(path, _FORBIDDEN_DB_IMPORTS)
    ]
    assert violations == []


def test_layers_import_in_supported_order() -> None:
    code = (
        "import syncope.domain\n"
        "import syncope.application\n"
        "import syncope.db\n"
        "import syncope.config\n"
        "import syncope.infra\n"
        "import syncope.ui\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


_SIBLING_CASES = {
    "syncope.application.dto.tasks.base": (
        "syncope.application.dto.tasks.catalog",
        "syncope.application.dto.tasks.full_sync",
        "syncope.application.dto.tasks.matching",
        "syncope.application.dto.tasks.playlist",
        "syncope.application.dto.tasks.playlist_sync",
        "syncope.application.dto.tasks.record",
        "syncope.application.dto.tasks.sync",
    ),
    "syncope.application.matching.builtin_rules.fast_hash": (
        "syncope.application.matching.builtin_rules.filename",
        "syncope.application.matching.builtin_rules.full_hash",
        "syncope.application.matching.builtin_rules.normalize",
        "syncope.application.matching.builtin_rules.tags",
    ),
    "syncope.application.catalog_sync.scope.planner": (
        "syncope.application.catalog_sync.scope.projection",
        "syncope.application.catalog_sync.scope.resolve",
    ),
}


def test_package_inits_do_not_eagerly_load_siblings() -> None:
    for module, siblings in _SIBLING_CASES.items():
        code = (
            f"import {module}, sys\n"
            f"loaded = [name for name in {siblings!r} if name in sys.modules]\n"
            "print(','.join(loaded))\n"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "", f"{module} eagerly loaded {result.stdout.strip()}"
