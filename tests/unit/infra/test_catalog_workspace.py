"""Private catalog workspace: run directories, quota and orphan cleanup."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from syncope.application.catalog.errors import CatalogQuotaError
from syncope.application.errors import CatalogConfigurationError
from syncope.infra.cache.workspace import (
    CATALOG_RUN_PREFIX,
    CacheBudget,
    CatalogWorkspace,
    cleanup_orphan_runs,
)


def test_workspace_creates_private_unique_run_directory(tmp_path: Path) -> None:
    workspace = CatalogWorkspace(tmp_path / "tmp", max_cache_bytes=100)
    workspace.start()
    first = workspace.run_dir
    assert first.is_dir() and first.name.startswith(CATALOG_RUN_PREFIX)
    staging = workspace.new_staging_path(r"C:\Music\song.mp3")
    assert staging.parent == first and staging.suffix == ".mp3" and not staging.exists()
    workspace.discard(staging)
    workspace.close()
    assert not first.exists()


def test_workspace_rejects_relative_and_linked_roots(tmp_path: Path) -> None:
    with pytest.raises(CatalogConfigurationError):
        CatalogWorkspace(Path("relative"), max_cache_bytes=1)
    link = tmp_path / "link"
    try:
        link.symlink_to(tmp_path, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is unavailable")
    with pytest.raises(CatalogConfigurationError):
        CatalogWorkspace(link, max_cache_bytes=1)


async def test_cache_budget_blocks_until_released() -> None:
    budget = CacheBudget(10)
    await budget.reserve(8)
    waiter = asyncio.create_task(budget.reserve(5))
    await asyncio.sleep(0.01)
    assert not waiter.done()
    await budget.release(8)
    await waiter
    assert budget.used == 5
    with pytest.raises(CatalogQuotaError):
        await budget.reserve(11)


def test_orphan_cleanup_only_removes_recognizable_runs(tmp_path: Path) -> None:
    root = tmp_path / "tmp"
    root.mkdir()
    orphan = root / f"{CATALOG_RUN_PREFIX}old"
    orphan.mkdir()
    (orphan / "stage.bin").write_bytes(b"data")
    unrelated = root / "keep-me"
    unrelated.mkdir()
    (unrelated / "file").write_bytes(b"data")
    assert cleanup_orphan_runs(root) == 1
    assert not orphan.exists()
    assert unrelated.exists() and (unrelated / "file").exists()


def test_playlist_cleanup_does_not_remove_catalog_runs(tmp_path: Path) -> None:
    from syncope.infra.cache.workspace import PLAYLIST_RUN_PREFIX

    root = tmp_path / "tmp"
    root.mkdir()
    catalog = root / f"{CATALOG_RUN_PREFIX}old"
    playlist = root / f"{PLAYLIST_RUN_PREFIX}old"
    catalog.mkdir()
    playlist.mkdir()
    assert cleanup_orphan_runs(root, prefix=PLAYLIST_RUN_PREFIX) == 1
    assert not playlist.exists()
    assert catalog.exists()
