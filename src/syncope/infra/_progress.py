"""Coalesced scan-progress delivery shared by device transports."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from syncope.domain.devices.scan import ScanPhase, ScanProgress, ScanProgressCallback


async def abort_relay(relay: ProgressRelay | None) -> None:
    """Stop a progress relay without masking the primary outcome."""
    if relay is not None:
        with contextlib.suppress(BaseException):
            await relay.abort()


@dataclass(frozen=True, slots=True)
class ProgressCounts:
    """Monotonic aggregate counters of one observation."""

    directories: int
    files: int
    issues: int


class ProgressRelay:
    """Coalesce worker counters into rate-limited async progress callbacks.

    Workers call the `record_*` methods from any thread. Callbacks run
    sequentially on the event loop that created the relay. A callback failure
    sets the cooperative stop event and is re-raised by `close`.
    """

    def __init__(
        self,
        callback: ScanProgressCallback,
        stop: threading.Event,
        interval: float,
        *,
        normalize_path: Callable[[str], str] = str,
    ) -> None:
        """Create a relay bound to the current event loop and start its task."""
        self._callback = callback
        self._stop = stop
        self._interval = interval
        self._normalize = normalize_path
        self._loop = asyncio.get_running_loop()
        self._lock = threading.Lock()
        self._wakeup = asyncio.Event()
        self._directories = 0
        self._files = 0
        self._issues = 0
        self._root: str | None = None
        self._path: str | None = None
        self._seen_directories: set[str] = set()
        self._seen_files: set[str] = set()
        self._seen_issues: set[str] = set()
        self._dirty = False
        self._wake_scheduled = False
        self._closed = False
        self._flush_on_close = False
        self._last_emit = 0.0
        self._error: BaseException | None = None
        self._task = self._loop.create_task(self._run())

    @property
    def error(self) -> BaseException | None:
        """Callback failure, if any."""
        return self._error

    def _record(
        self,
        *,
        directory: bool = False,
        file: bool = False,
        issue: bool = False,
        root: object,
        path: object,
    ) -> None:
        """Update counters atomically and schedule one coalesced wake-up."""
        text = str(path)
        key = self._normalize(text)
        with self._lock:
            changed = False
            if directory and key not in self._seen_directories:
                self._seen_directories.add(key)
                self._directories += 1
                changed = True
            if file and key not in self._seen_files:
                self._seen_files.add(key)
                self._files += 1
                changed = True
            if issue and key not in self._seen_issues:
                self._seen_issues.add(key)
                self._issues += 1
                changed = True
            if not changed:
                return
            self._root = str(root)
            self._path = text
            self._dirty = True
            schedule = not self._wake_scheduled and not self._closed
            if schedule:
                self._wake_scheduled = True
        if schedule:
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._wakeup.set)

    def record_directory(self, root: object, path: object) -> None:
        """Count one observed directory."""
        self._record(directory=True, root=root, path=path)

    def record_file(self, root: object, path: object) -> None:
        """Count one observed regular file."""
        self._record(file=True, root=root, path=path)

    def record_issue(self, root: object, path: object) -> None:
        """Count one observation issue."""
        self._record(issue=True, root=root, path=path)

    def counts(self) -> ProgressCounts:
        """Return the latest aggregate counters."""
        with self._lock:
            return ProgressCounts(self._directories, self._files, self._issues)

    def _closed_now(self) -> bool:
        """Read the closed flag under the counter lock."""
        with self._lock:
            return self._closed

    async def _emit_pending(self) -> None:
        """Deliver the latest counters as one RUNNING event, if anything changed."""
        with self._lock:
            if not self._dirty:
                return
            self._dirty = False
            progress = ScanProgress(
                phase=ScanPhase.RUNNING,
                directories=self._directories,
                files=self._files,
                issues=self._issues,
                root=self._root,
                path=self._path,
            )
            self._last_emit = time.monotonic()
        await self._callback(progress)

    async def _run(self) -> None:
        """Emit rate-limited progress until the relay is closed or aborted."""
        try:
            while True:
                await self._wakeup.wait()
                self._wakeup.clear()
                if self._closed_now():
                    if self._flush_on_close:
                        await self._emit_pending()
                    return
                with self._lock:
                    self._wake_scheduled = False
                    delay = self._interval - (time.monotonic() - self._last_emit)
                if delay > 0:
                    await asyncio.sleep(delay)
                if self._closed_now():
                    if self._flush_on_close:
                        await self._emit_pending()
                    return
                await self._emit_pending()
        except asyncio.CancelledError:
            raise
        except BaseException as error:
            self._error = error
            self._stop.set()

    async def _drain(self) -> BaseException | None:
        """Wait for the relay task, deferring cancellation of the calling task.

        Cancelling the caller must not abandon the relay task, and a repeated
        cancellation during cleanup must still be raised afterward.
        """
        cancelled = False
        while not self._task.done():
            try:
                await asyncio.shield(self._task)
            except asyncio.CancelledError:
                cancelled = True
            except BaseException:
                break
        if self._task.cancelled():
            cancelled = True
        if cancelled:
            return asyncio.CancelledError()
        if self._error is not None:
            return self._error
        return self._task.exception()

    async def close(self) -> None:
        """Stop the relay after the final pending callback and surface its error.

        Cancellation of the calling task is never suppressed: the relay task is
        awaited to completion first, then the cancellation is raised again.
        """
        with self._lock:
            self._closed = True
            self._flush_on_close = True
        self._wakeup.set()
        outcome = await self._drain()
        if outcome is not None:
            raise outcome

    async def abort(self) -> None:
        """Stop the relay immediately, cancelling an in-flight callback.

        Cleanup errors are suppressed, but cancellation of the calling task is
        restored after the relay task has finished.
        """
        with self._lock:
            self._closed = True
        self._wakeup.set()
        if not self._task.done():
            self._task.cancel()
        outcome = await self._drain()
        if isinstance(outcome, asyncio.CancelledError):
            raise outcome
