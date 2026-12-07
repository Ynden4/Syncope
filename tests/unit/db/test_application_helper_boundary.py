"""db repositories must reuse application-owned helpers instead of clones."""

from __future__ import annotations

import ast
import hashlib
from pathlib import Path

from syncope.db.repositories import full_sync, playlist_sync, sync

_REPOSITORIES = Path(__file__).resolve().parents[3] / "src" / "syncope" / "db" / "repositories"

_HELPERS: dict[str, tuple[str, str]] = {
    "normalize_comparison_text": ("matching.py", "syncope.application.matching.builtin_rules.normalize"),
    "scope_contains": ("matching.py", "syncope.application.matching.paths"),
    "scope_path_key": ("_matching_scope.py", "syncope.application.matching.paths"),
    "planned_actions": ("full_sync.py", "syncope.application.full_sync.ledger"),
    "full_sync_config_fingerprint": ("full_sync.py", "syncope.application.full_sync.models"),
    "ensure_transition": ("tasks.py", "syncope.application.dto.tasks.base"),
}


def _tree(module: str) -> ast.Module:
    return ast.parse((_REPOSITORIES / module).read_text(encoding="utf-8"), filename=module)


def test_repositories_import_the_six_application_helpers() -> None:
    imported: set[str] = set()
    for module in {module for module, _owner in _HELPERS.values()}:
        for node in ast.walk(_tree(module)):
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                imported.update(alias.name for alias in node.names)
    assert set(_HELPERS) <= imported


def test_repositories_do_not_redefine_application_helpers() -> None:
    duplicates: list[str] = []
    for module in {module for module, _owner in _HELPERS.values()}:
        for node in ast.walk(_tree(module)):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in _HELPERS:
                duplicates.append(f"{module}:{node.lineno}:{node.name}")
    assert duplicates == []


def test_digest_helpers_keep_their_byte_output() -> None:
    assert full_sync._digest("") == hashlib.sha256(b"").hexdigest()
    assert full_sync._digest("Дорожка") == hashlib.sha256("Дорожка".encode()).hexdigest()
    for module in (sync, playlist_sync):
        assert module._digest(b"") == hashlib.sha256(b"").hexdigest()
        assert module._digest("Дорожка".encode()) == hashlib.sha256("Дорожка".encode()).hexdigest()
