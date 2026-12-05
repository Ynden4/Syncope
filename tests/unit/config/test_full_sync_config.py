"""Full-sync configuration defaults and validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from syncope.config.models import AppConfig, FullSyncConfig, ScopePolicy


def _config(full_sync: dict[str, object] | None = None) -> AppConfig:
    payload: dict[str, object] = {
        "schema_version": 1,
        "devices": {
            "master": "pc",
            "items": [
                {"id": "pc", "kind": "windows", "name": "PC"},
                {"id": "phone", "kind": "android", "name": "Phone", "serial": "s"},
            ],
        },
    }
    if full_sync is not None:
        payload["full_sync"] = full_sync
    return AppConfig.model_validate(payload)


def test_full_sync_defaults_to_device_scope() -> None:
    config = _config()
    assert config.full_sync == FullSyncConfig()
    assert config.full_sync.scope_policy is ScopePolicy.DEVICE


def test_full_sync_reads_catalog_scope() -> None:
    config = _config({"scope_policy": "catalog_scope"})
    assert config.full_sync.scope_policy is ScopePolicy.CATALOG_SCOPE


def test_full_sync_rejects_unknown_scope_policy() -> None:
    with pytest.raises(ValidationError):
        _config({"scope_policy": "everything"})
