"""Immutable application DTOs (ADR-0026)."""

from __future__ import annotations

import importlib
from typing import Any

_BY_MODULE: dict[str, tuple[str, ...]] = {
    "syncope.application.dto.devices": (
        "AdbScanOptions",
        "DeviceAvailability",
        "DeviceCard",
        "DeviceEntry",
        "ScanOptions",
    ),
    "syncope.application.dto.tasks.base": (
        "MAX_DIAGNOSTICS",
        "PAYLOAD_VERSION",
        "TaskContext",
        "TaskCursor",
        "TaskDiagnostic",
        "TaskError",
        "TaskEvent",
        "TaskEventDraft",
        "TaskEventType",
        "TaskId",
        "TaskKind",
        "TaskPage",
        "TaskProgress",
        "TaskState",
        "TaskSummary",
        "bounded_text",
        "escape_control",
    ),
    "syncope.application.dto.tasks.record": ("TaskRecord",),
}

_LAZY_EXPORTS: dict[str, str] = {name: module for module, names in _BY_MODULE.items() for name in names}


def __getattr__(name: str) -> Any:
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


__all__ = [
    "MAX_DIAGNOSTICS",
    "PAYLOAD_VERSION",
    "AdbScanOptions",
    "DeviceAvailability",
    "DeviceCard",
    "DeviceEntry",
    "ScanOptions",
    "TaskContext",
    "TaskCursor",
    "TaskDiagnostic",
    "TaskError",
    "TaskEvent",
    "TaskEventDraft",
    "TaskEventType",
    "TaskId",
    "TaskKind",
    "TaskPage",
    "TaskProgress",
    "TaskRecord",
    "TaskState",
    "TaskSummary",
    "bounded_text",
    "escape_control",
]
