"""Public facades of ready packages resolve every name in `__all__`."""

import importlib

import pytest

PACKAGES = [
    "syncope.application.dto",
    "syncope.application.tasks",
    "syncope.application.devices",
    "syncope.bootstrap",
    "syncope.infra.proc",
    "syncope.config",
    "syncope.logging",
    "syncope.domain",
    "syncope.domain.tracks",
    "syncope.domain.playlists",
    "syncope.domain.devices",
    "syncope.domain.paths",
    "syncope.domain.sync",
    "syncope.domain.deletion",
    "syncope.domain.matching",
    "syncope.domain.snapshots",
    "syncope.db",
    "syncope.db.models",
    "syncope.db.mappers",
    "syncope.db.repositories",
    "syncope.infra.fs",
    "syncope.infra.adb",
]


@pytest.mark.parametrize("package", PACKAGES)
def test_all_exports_resolve(package: str) -> None:
    module = importlib.import_module(package)
    assert module.__all__
    for name in module.__all__:
        assert getattr(module, name) is not None
