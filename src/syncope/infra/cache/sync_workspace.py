"""Infra-owned staging workspace for catalog synchronization copies."""

from __future__ import annotations

import asyncio
from pathlib import Path

from syncope.infra.cache.workspace import CatalogWorkspace, cleanup_orphan_runs, ensure_outside_roots

_SYNC_PREFIX = "syncope-sync-"


class CatalogSyncWorkspace:
    """`CatalogWorkspace` adapted to the application sync-workspace port."""

    def __init__(self, root: Path, *, max_cache_bytes: int) -> None:
        self._max_cache_bytes = max_cache_bytes
        self._workspace = CatalogWorkspace(root, max_cache_bytes=max_cache_bytes, prefix=_SYNC_PREFIX)

    @property
    def max_cache_bytes(self) -> int:
        return self._max_cache_bytes

    async def start(self) -> None:
        await asyncio.to_thread(self._workspace.start)

    def new_staging_path(self, raw_path: str) -> Path:
        return self._workspace.new_staging_path(raw_path)

    async def reserve(self, size: int) -> None:
        await self._workspace.reserve(size)

    async def release(self, size: int) -> None:
        await self._workspace.release(size)

    def discard(self, path: Path) -> None:
        self._workspace.discard(path)

    async def close(self) -> None:
        await asyncio.to_thread(self._workspace.close)

    async def cleanup_orphan_runs(self) -> int:
        return await asyncio.to_thread(cleanup_orphan_runs, self._workspace.root, prefix=_SYNC_PREFIX)

    def ensure_outside_roots(self, managed_roots: tuple[Path, ...]) -> None:
        ensure_outside_roots(self._workspace.root, managed_roots)


__all__ = ["CatalogSyncWorkspace"]
