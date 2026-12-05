"""Architecture gate: exception ownership, imports and package layout."""

from __future__ import annotations

import ast
from collections.abc import Iterable
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = PROJECT_ROOT / "src"
TESTS_ROOT = PROJECT_ROOT / "tests"
EXCEPTION_FILES = frozenset({"errors.py", "exceptions.py"})
LAYER_BASES = frozenset(
    {
        "ApplicationError",
        "ConfigError",
        "DatabaseError",
        "DomainError",
        "InfrastructureError",
        "LoggingError",
        "SyncopeBaseError",
    }
)
BUILTIN_EXCEPTIONS = frozenset(
    {
        "AssertionError",
        "BaseException",
        "EOFError",
        "Exception",
        "FileNotFoundError",
        "IOError",
        "KeyError",
        "LookupError",
        "NotImplementedError",
        "OSError",
        "PermissionError",
        "RuntimeError",
        "TimeoutError",
        "TypeError",
        "UnicodeDecodeError",
        "UnicodeError",
        "ValueError",
    }
)


def _python_files(root: Path) -> Iterable[Path]:
    return sorted(path for path in root.rglob("*.py") if "__pycache__" not in path.parts)


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _class_bases(tree: ast.Module) -> dict[str, set[str]]:
    bases: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            names = {base.id for base in node.bases if isinstance(base, ast.Name)}
            bases.setdefault(node.name, set()).update(names)
    return bases


def _all_classes(files: Iterable[Path]) -> list[tuple[Path, ast.ClassDef]]:
    return [(path, node) for path in files for node in ast.walk(_tree(path)) if isinstance(node, ast.ClassDef)]


def _collect_bases(files: Iterable[Path]) -> dict[str, set[str]]:
    bases: dict[str, set[str]] = {}
    for path in files:
        for name, parents in _class_bases(_tree(path)).items():
            bases.setdefault(name, set()).update(parents)
    return bases


def _exception_names(bases: dict[str, set[str]], error_files: Iterable[Path]) -> set[str]:
    known = set(BUILTIN_EXCEPTIONS)
    changed = True
    while changed:
        changed = False
        for name, parents in bases.items():
            if name not in known and parents & known:
                known.add(name)
                changed = True
    for path in error_files:
        for node in ast.walk(_tree(path)):
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Name)
                and node.value.id in known
            ):
                known.add(node.targets[0].id)
    return known - set(BUILTIN_EXCEPTIONS)


def _literal_all(tree: ast.Module) -> set[str]:
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "__all__"
        ):
            try:
                value = ast.literal_eval(node.value)
            except ValueError:
                return set()
            if isinstance(value, (list, tuple)):
                return {str(item) for item in value}
    return set()


def _module_name(path: Path) -> str:
    if SRC_ROOT in path.parents:
        return ".".join((*path.relative_to(SRC_ROOT).with_suffix("").parts,))
    return ".".join(("tests", *path.relative_to(TESTS_ROOT).with_suffix("").parts))


def _is_error_module(path: Path) -> bool:
    return path.name in EXCEPTION_FILES


def _all_python_files() -> list[Path]:
    return [*_python_files(SRC_ROOT), *_python_files(TESTS_ROOT)]


def test_exception_classes_live_only_in_error_modules() -> None:
    files = _all_python_files()
    bases = _collect_bases(files)
    exception_names = _exception_names(bases, [path for path in files if _is_error_module(path)])
    violations = [
        f"{path.relative_to(PROJECT_ROOT)}:{node.lineno} {node.name}"
        for path, node in _all_classes(files)
        if node.name in exception_names and not _is_error_module(path)
    ]
    assert not violations, "exception classes outside errors.py/exceptions.py:\n" + "\n".join(violations)


def test_exceptions_module_defines_only_layer_bases() -> None:
    path = SRC_ROOT / "syncope" / "exceptions.py"
    tree = _tree(path)
    classes = {node.name for node in tree.body if isinstance(node, ast.ClassDef)}
    assert classes == LAYER_BASES
    assert _literal_all(tree) == LAYER_BASES
    imports = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        and (
            (
                isinstance(node, ast.Import)
                and any(alias.name == "syncope" or alias.name.startswith("syncope.") for alias in node.names)
            )
            or (isinstance(node, ast.ImportFrom) and node.module is not None and node.module.startswith("syncope"))
        )
    ]
    assert not imports, "syncope.exceptions must not import project modules"


def test_exception_imports_come_only_from_error_modules() -> None:
    files = _all_python_files()
    bases = _collect_bases(files)
    exception_names = _exception_names(bases, [path for path in files if _is_error_module(path)])
    violations: list[str] = []
    for path in files:
        tree = _tree(path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            module = node.module or ""
            if node.level:
                package = _module_name(path).split(".")
                module = ".".join(
                    [*package[: len(package) - node.level], module] if module else package[: len(package) - node.level]
                )
            if module == "syncope.exceptions" or module.endswith((".errors", ".exceptions")):
                continue
            for alias in node.names:
                if alias.name in exception_names:
                    violations.append(f"{path.relative_to(PROJECT_ROOT)}:{node.lineno} {alias.name} from {module}")
    assert not violations, "exception names imported from non-error modules:\n" + "\n".join(violations)


def test_non_error_modules_do_not_advertise_exceptions() -> None:
    files = _all_python_files()
    bases = _collect_bases(files)
    exception_names = _exception_names(bases, [path for path in files if _is_error_module(path)])
    violations: list[str] = []
    for path in _python_files(SRC_ROOT):
        if _is_error_module(path):
            continue
        exported = _literal_all(_tree(path)) & exception_names
        if exported:
            violations.append(f"{path.relative_to(PROJECT_ROOT)}: {sorted(exported)}")
    assert not violations, "non-error modules re-export exceptions:\n" + "\n".join(violations)


def test_error_modules_export_only_project_exceptions() -> None:
    files = _all_python_files()
    bases = _collect_bases(files)
    error_files = [path for path in files if _is_error_module(path)]
    exception_names = _exception_names(bases, error_files)
    rooted = {"SyncopeBaseError"}
    aliases: list[tuple[str, str]] = []
    for path in error_files:
        for node in ast.walk(_tree(path)):
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Name)
            ):
                aliases.append((node.targets[0].id, node.value.id))
    changed = True
    while changed:
        changed = False
        for name, parents in bases.items():
            if name not in rooted and parents & rooted:
                rooted.add(name)
                changed = True
        for name, value in aliases:
            if name not in rooted and value in rooted:
                rooted.add(name)
                changed = True
    violations: list[str] = []
    for path in error_files:
        tree = _tree(path)
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name in exception_names and node.name not in rooted:
                violations.append(f"{path.relative_to(PROJECT_ROOT)}:{node.lineno} {node.name}")
        for name in _literal_all(tree) & exception_names:
            if name not in rooted:
                violations.append(f"{path.relative_to(PROJECT_ROOT)}: __all__ {name}")
    assert not violations, "error classes not rooted at SyncopeBaseError:\n" + "\n".join(violations)


def test_catalog_scope_package_layout() -> None:
    catalog_sync = SRC_ROOT / "syncope" / "application" / "catalog_sync"
    assert (catalog_sync / "scope" / "__init__.py").is_file()
    assert not list(catalog_sync.glob("scope_*.py"))
