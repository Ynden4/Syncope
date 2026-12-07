"""Scope-aware snapshot provision, planning and projection."""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, str] = {
    "ScopeSnapshotProvider": f"{__name__}.planner",
    "plan_scope": f"{__name__}.planner",
    "plan_to_dict": f"{__name__}.projection",
    "resolve_sync_scope": f"{__name__}.resolve",
}


def __getattr__(name: str) -> Any:
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


__all__ = ["ScopeSnapshotProvider", "plan_scope", "plan_to_dict", "resolve_sync_scope"]
