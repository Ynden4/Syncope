"""OS-backed single-executor ownership bound to the SQLite file path (ADR-0026).

The lock is held by the operating system and is released when the process dies;
the presence of the lock file alone means nothing and no foreign lock file is
ever deleted. Read-only commands never acquire it.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from sqlalchemy.engine import URL, make_url

from syncope.application.errors import ExecutorBusyError

if sys.platform == "win32":
    import msvcrt
else:  # pragma: no cover - exercised on POSIX
    import fcntl


def lock_path_for_url(url: str | URL) -> Path | None:
    """Canonical sidecar lock path of a file-backed SQLite database, else `None`."""
    parsed = url if isinstance(url, URL) else make_url(url)
    if not parsed.drivername.startswith("sqlite"):
        return None
    database = parsed.database
    if not database or database == ":memory:" or database.startswith("file:"):
        return None
    path = Path(database).expanduser().resolve(strict=False)
    return path.with_name(path.name + ".executor.lock")


class FileExecutorOwnership:
    """Non-blocking OS lock on `<database>.executor.lock`."""

    def __init__(self, lock_path: Path) -> None:
        self._path = lock_path
        self._handle: int | None = None

    @property
    def path(self) -> Path:
        """Sidecar file path; its existence is not an ownership signal."""
        return self._path

    def acquire(self) -> None:
        """Take the OS lock or raise `ExecutorBusyError` before any task exists."""
        if self._handle is not None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        handle = os.open(self._path, os.O_RDWR | os.O_CREAT)
        try:
            if os.fstat(handle).st_size == 0:
                os.write(handle, b"\0")
            if sys.platform == "win32":
                os.lseek(handle, 0, os.SEEK_SET)
                msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
            else:  # pragma: no cover - exercised on POSIX
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(handle)
            raise ExecutorBusyError(
                f"another executor is already running for this database (lock: {self._path}); "
                "read-only commands remain available"
            ) from exc
        except BaseException:
            os.close(handle)
            raise
        self._handle = handle

    def release(self) -> None:
        """Release the lock; the sidecar file is left in place."""
        handle = self._handle
        self._handle = None
        if handle is None:
            return
        try:
            if sys.platform == "win32":
                os.lseek(handle, 0, os.SEEK_SET)
                msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
            else:  # pragma: no cover - exercised on POSIX
                fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            os.close(handle)


class InProcessExecutorOwnership:
    """Ownership for in-memory databases and tests; never contended by processes."""

    def __init__(self) -> None:
        self.acquired = False

    def acquire(self) -> None:
        """Mark ownership taken."""
        self.acquired = True

    def release(self) -> None:
        """Mark ownership released."""
        self.acquired = False
