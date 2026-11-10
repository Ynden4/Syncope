"""Shared helpers for configuration unit tests."""

from copy import deepcopy
from pathlib import Path
from typing import Any

MINIMAL_CONFIG: dict[str, Any] = {
    "schema_version": 1,
    "devices": {
        "master": "pc",
        "items": [
            {"id": "pc", "kind": "windows", "name": "PC"},
        ],
    },
}


def config_data() -> dict[str, Any]:
    return deepcopy(MINIMAL_CONFIG)


def device(data: dict[str, Any], device_id: str) -> dict[str, Any]:
    for item in data["devices"]["items"]:
        if item["id"] == device_id:
            return item
    raise AssertionError(f"unknown test device: {device_id}")


def add_device(data: dict[str, Any], device: dict[str, Any]) -> dict[str, Any]:
    data["devices"]["items"].append(device)
    return device


def set_path(data: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    current: dict[str, Any] = data
    for key in path[:-1]:
        child = current.get(key)
        if not isinstance(child, dict):
            child = {}
            current[key] = child
        current = child
    current[path[-1]] = value


def write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path
