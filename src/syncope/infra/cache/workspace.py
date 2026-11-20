"""Private temporary workspace and shared cache budget for Android pulls (ADR-0027).

Only recognizable `syncope-catalog-*` run directories are ever removed. The
workspace never publishes a staging file into a managed root and never touches
unrelated cache/tmp content.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
from pathlib import Path, PurePath
from uuid import uuid4

from syncope.application.catalog.errors import CatalogQuotaError
from syncope.application.errors import CatalogConfigurationError

CATALOG_RUN_PREFIX = "syncope-catalog-"
PLAYLIST_RUN_PREFIX = "syncope-playlists-"
_STAGING_PREFIX = "stage-"
_MAX_SUFFIX = 16


def _normalized(path: Path) -> str:
    return os.path.normcase(str(path.absolute()))


def _checked_root(root: Path) -> Path:
    if not root.is_absolute():
        raise CatalogConfigurationError("catalog temporary root must be an absolute path")
    if root.is_symlink():
        raise CatalogConfigurationError("catalog temporary root must not be a symlink or junction")
    resolved = root.resolve(strict=False)
    if _normalized(resolved) != _normalized(root):
        raise CatalogConfigurationError("catalog temporary root resolves through a link or reparse point")
    return resolved


def ensure_outside_roots(root: Path, roots: tuple[Path, ...]) -> None:
    """Reject a temporary root nested inside a managed root of the same platform."""
    root_text = _normalized(root)
    for managed in roots:
        managed_text = _normalized(managed)
        if root_text == managed_text or root_text.startswith(managed_text.rstrip("\\/") + os.sep):
            raise CatalogConfigurationError("catalog temporary root must not be inside a managed device root")


class CacheBudget:
    """Shared byte budget reserved before a pull and released after cleanup."""

    def __init__(self, max_bytes: int) -> None:
        if type(max_bytes) is not int or max_bytes <= 0:
            raise CatalogConfigurationError("catalog cache budget must be a positive integer")
        self._max = max_bytes
        self._used = 0
        self._condition = asyncio.Condition()

    @property
    def used(self) -> int:
        return self._used

    async def reserve(self, size: int) -> None:
        if type(size) is not int or size < 0:
            raise CatalogQuotaError("cache reservation size must be a non-negative integer")
        if size > self._max:
            raise CatalogQuotaError("file exceeds the catalog cache budget")
        async with self._condition:
            while self._used + size > self._max:
                await self._condition.wait()
            self._used += size

    async def release(self, size: int) -> None:
        async with self._condition:
            self._used = max(0, self._used - size)
            self._condition.notify_all()


class CatalogWorkspace:
    """One private run directory plus the shared pull budget."""

    def __init__(
        self,
        root: Path,
        *,
        max_cache_bytes: int,
        prefix: str = CATALOG_RUN_PREFIX,
    ) -> None:
        if not prefix or any(char in prefix for char in "\\/:*?\"<>|"):
            raise CatalogConfigurationError("workspace prefix must be a plain non-empty name prefix")
        self._root = _checked_root(root)
        self._budget = CacheBudget(max_cache_bytes)
        self._prefix = prefix
        self._run_dir: Path | None = None
        self._closed = False

    @property
    def root(self) -> Path:
        return self._root

    @property
    def run_dir(self) -> Path:
        if self._run_dir is None:
            raise CatalogConfigurationError("catalog workspace has not started")
        return self._run_dir

    def start(self) -> None:
        """Create a private unique run directory under the checked root."""
        if self._closed:
            raise CatalogConfigurationError("catalog workspace is closed")
        if self._run_dir is not None:
            return
        self._root.mkdir(parents=True, exist_ok=True)
        run_dir = self._root / f"{self._prefix}{uuid4().hex}"
        run_dir.mkdir(mode=0o700)
        with contextlib.suppress(OSError):
            os.chmod(run_dir, 0o700)
        self._run_dir = run_dir

    def new_staging_path(self, raw_path: str) -> Path:
        """A unique non-existing path with the original suffix for mutagen."""
        suffix = PurePath(raw_path).suffix
        if not suffix or len(suffix) > _MAX_SUFFIX or any(ord(char) < 32 for char in suffix):
            suffix = ""
        for _ in range(8):
            path = self.run_dir / f"{_STAGING_PREFIX}{uuid4().hex}{suffix}"
            if not path.exists():
                return path
        raise CatalogConfigurationError("cannot allocate a unique staging file")

    async def reserve(self, size: int) -> None:
        await self._budget.reserve(size)

    async def release(self, size: int) -> None:
        await self._budget.release(size)

    def discard(self, path: Path) -> None:
        """Delete one staging file owned by this run, ignoring absent files."""
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)

    def close(self) -> None:
        """Remove the owned run directory; unrelated tmp content is untouched."""
        if self._closed:
            return
        self._closed = True
        run_dir = self._run_dir
        self._run_dir = None
        if run_dir is None or not run_dir.name.startswith(self._prefix):
            return
        shutil.rmtree(run_dir, ignore_errors=True)


def cleanup_orphan_runs(root: Path, *, prefix: str = CATALOG_RUN_PREFIX) -> int:
    """Remove only recognizable run directories of this workspace prefix."""
    if not prefix:
        return 0
    if not root.is_dir():
        return 0
    removed = 0
    for entry in root.iterdir():
        if not entry.name.startswith(prefix):
            continue
        if entry.is_symlink() or not entry.is_dir():
            continue
        shutil.rmtree(entry, ignore_errors=True)
        removed += 1
    return removed


__all__ = [
    "CATALOG_RUN_PREFIX",
    "PLAYLIST_RUN_PREFIX",
    "CacheBudget",
    "CatalogWorkspace",
    "cleanup_orphan_runs",
    "ensure_outside_roots",
]
