"""Single-pass observation engine for Windows device roots."""

from __future__ import annotations

import asyncio
import contextlib
import os
import stat
import sys
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath

from syncope.domain.devices.models import Device, DeviceKind, path_key
from syncope.domain.devices.scan import (
    ScanIssue,
    ScanIssueKind,
    ScanPhase,
    ScanProgress,
    ScanProgressCallback,
)
from syncope.infra.fs import _paths, _win32
from syncope.infra.fs._runtime import run_blocking, shutdown_executor
from syncope.infra.fs.errors import (
    DeviceAccessError,
    DeviceNotADirectoryError,
    DeviceNotAFileError,
    DeviceNotFoundError,
    DeviceRootUnavailableError,
    DeviceUnsafePathError,
    WindowsDeviceError,
)


@dataclass(frozen=True, slots=True)
class ScanJob:
    """One physical subtree to observe."""

    root: PureWindowsPath
    path: PureWindowsPath
    is_root: bool


@dataclass(frozen=True, slots=True)
class FileFact:
    """Observed regular file."""

    path: PureWindowsPath
    size: int
    modified_at: datetime


@dataclass(frozen=True, slots=True)
class ScanOutcome:
    """Merged observation of all jobs."""

    facts: tuple[FileFact, ...]
    issues: tuple[ScanIssue, ...]


@dataclass(frozen=True, slots=True)
class _Counts:
    directories: int
    files: int
    issues: int


@dataclass(frozen=True, slots=True)
class _JobOutcome:
    facts: tuple[FileFact, ...]
    issues: tuple[ScanIssue, ...]
    fatal: BaseException | None = None


class _StopWalkError(Exception):
    """Internal cooperative stop signal for a worker."""


class _ProgressRelay:
    """Coalesce worker counters into rate-limited progress callbacks."""

    def __init__(
        self,
        callback: ScanProgressCallback,
        stop: threading.Event,
        interval: float,
    ) -> None:
        self._callback = callback
        self._stop = stop
        self._interval = interval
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
        root: PureWindowsPath,
        path: PureWindowsPath,
    ) -> None:
        key = path_key(DeviceKind.WINDOWS, str(path))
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
            self._path = str(path)
            self._dirty = True
            schedule = not self._wake_scheduled and not self._closed
            if schedule:
                self._wake_scheduled = True
        if schedule:
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._wakeup.set)

    def record_directory(self, root: PureWindowsPath, path: PureWindowsPath) -> None:
        """Count one observed directory."""
        self._record(directory=True, root=root, path=path)

    def record_file(self, root: PureWindowsPath, path: PureWindowsPath) -> None:
        """Count one observed regular file."""
        self._record(file=True, root=root, path=path)

    def record_issue(self, root: PureWindowsPath, path: PureWindowsPath) -> None:
        """Count one observation issue."""
        self._record(issue=True, root=root, path=path)

    def counts(self) -> _Counts:
        """Return the latest aggregate counters."""
        with self._lock:
            return _Counts(self._directories, self._files, self._issues)

    def _closed_now(self) -> bool:
        with self._lock:
            return self._closed

    async def _run(self) -> None:
        try:
            while True:
                await self._wakeup.wait()
                self._wakeup.clear()
                if self._closed_now():
                    return
                with self._lock:
                    self._wake_scheduled = False
                    delay = self._interval - (time.monotonic() - self._last_emit)
                if delay > 0:
                    await asyncio.sleep(delay)
                if self._closed_now():
                    return
                with self._lock:
                    if not self._dirty:
                        continue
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
        except asyncio.CancelledError:
            raise
        except BaseException as error:
            self._error = error
            self._stop.set()

    async def close(self) -> None:
        """Stop the relay after the final pending callback and surface its error."""
        with self._lock:
            self._closed = True
        self._wakeup.set()
        if not self._task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        if self._error is not None:
            raise self._error

    async def abort(self) -> None:
        """Stop the relay immediately, cancelling an in-flight callback."""
        with self._lock:
            self._closed = True
        self._wakeup.set()
        if not self._task.done():
            self._task.cancel()
        with contextlib.suppress(BaseException):
            await self._task


def issue_from_error(path: PureWindowsPath | str, error: BaseException) -> ScanIssue:
    """Convert an expected filesystem failure into a scan issue."""
    typed: WindowsDeviceError
    if isinstance(error, OSError) and not isinstance(error, WindowsDeviceError):
        typed = _paths.translate_os_error(error, str(path))
    elif isinstance(error, WindowsDeviceError):
        typed = error
    else:
        typed = WindowsDeviceError(str(error))
    if isinstance(typed, DeviceAccessError):
        kind = ScanIssueKind.ACCESS_DENIED
    elif isinstance(typed, DeviceNotFoundError):
        kind = ScanIssueKind.NOT_FOUND
    elif isinstance(typed, DeviceUnsafePathError):
        kind = ScanIssueKind.UNSAFE_OBJECT
    elif isinstance(typed, (DeviceNotAFileError, DeviceNotADirectoryError)):
        kind = ScanIssueKind.UNSUPPORTED_OBJECT
    else:
        kind = ScanIssueKind.IO_ERROR
    return ScanIssue(path=str(path), kind=kind, message=str(typed))


def _mtime_from_stat(value: os.stat_result) -> datetime:
    seconds, nanoseconds = divmod(value.st_mtime_ns, 1_000_000_000)
    return datetime.fromtimestamp(seconds, tz=UTC).replace(microsecond=nanoseconds // 1000)


def _is_reparse(value: os.stat_result) -> bool:
    attributes = getattr(value, "st_file_attributes", 0)
    return bool(attributes & _win32.FILE_ATTRIBUTE_REPARSE_POINT)


def _precheck_target(stop: threading.Event, job: ScanJob) -> None:
    """Reject a canonical file target before walking its parent root."""
    if job.is_root or stop.is_set():
        return
    try:
        value = os.stat(job.path, follow_symlinks=False)
    except FileNotFoundError:
        return
    except OSError:
        return
    if _is_reparse(value):
        return
    if not stat.S_ISDIR(value.st_mode):
        raise DeviceNotADirectoryError(f"scan target is not a directory: {job.path}")


def precheck_targets(stop: threading.Event, jobs: Sequence[ScanJob]) -> None:
    """Validate that explicit scan targets are directories when they exist."""
    for job in jobs:
        _precheck_target(stop, job)


def normalize_jobs(jobs: Sequence[ScanJob]) -> tuple[ScanJob, ...]:
    """Deduplicate exact physical paths."""
    unique: dict[str, ScanJob] = {}
    for job in jobs:
        unique.setdefault(path_key(DeviceKind.WINDOWS, str(job.path)), job)
    return tuple(sorted(unique.values(), key=lambda job: _paths.path_sort_key(job.path)))


def _plan_jobs(jobs: Sequence[ScanJob]) -> tuple[tuple[ScanJob, ...], tuple[tuple[ScanJob, str], ...]]:
    """Split nested jobs into fallbacks used only when their parent was incomplete.

    A nested root must not silently disappear if its parent root is
    inaccessible or replaced, so it is observed when the covering job reports
    issues. In the normal case it is not walked twice.
    """
    unique: dict[str, ScanJob] = {}
    for job in jobs:
        unique.setdefault(path_key(DeviceKind.WINDOWS, str(job.path)), job)
    ordered = sorted(
        unique.values(),
        key=lambda job: (len(PureWindowsPath(job.path).parts), _paths.path_sort_key(job.path)),
    )
    primary: list[ScanJob] = []
    fallbacks: list[tuple[ScanJob, str]] = []
    for job in ordered:
        path = PureWindowsPath(job.path)
        covering = next(
            (parent for parent in primary if path.is_relative_to(PureWindowsPath(parent.path))),
            None,
        )
        if covering is None:
            primary.append(job)
        else:
            fallbacks.append((job, path_key(DeviceKind.WINDOWS, str(covering.path))))
    return tuple(primary), tuple(sorted(fallbacks, key=lambda item: _paths.path_sort_key(item[0].path)))


def _walk_job(
    job: ScanJob,
    device: Device,
    *,
    with_facts: bool,
    stop: threading.Event,
    relay: _ProgressRelay | None,
) -> _JobOutcome:
    facts: list[FileFact] = []
    issues: list[ScanIssue] = []
    try:
        _walk(job, device, with_facts=with_facts, stop=stop, relay=relay, facts=facts, issues=issues)
        return _JobOutcome(tuple(facts), tuple(issues))
    except _StopWalkError:
        return _JobOutcome(tuple(facts), tuple(issues))
    except Exception as error:
        return _JobOutcome(tuple(facts), tuple(issues), fatal=error)


def _record_issue(
    issues: list[ScanIssue],
    relay: _ProgressRelay | None,
    root: PureWindowsPath,
    path: PureWindowsPath,
    error: BaseException,
) -> None:
    issue = issue_from_error(path, error)
    issues.append(issue)
    if relay is not None:
        relay.record_issue(root, path)


def _walk(
    job: ScanJob,
    device: Device,
    *,
    with_facts: bool,
    stop: threading.Event,
    relay: _ProgressRelay | None,
    facts: list[FileFact],
    issues: list[ScanIssue],
) -> None:
    try:
        root_chain = _paths.pin_device_root(job.root)
    except (WindowsDeviceError, OSError) as error:
        _record_issue(issues, relay, job.root, job.root, error)
        return

    target_chain: list[_win32.Handle] = []
    dynamic: list[tuple[int, _win32.Handle]] = []
    preopened: dict[str, tuple[int, _win32.Handle]] = {}
    try:
        if job.path != job.root:
            try:
                target_chain = _paths.pin_below(job.root, job.path)
            except DeviceNotFoundError:
                return
            except DeviceNotADirectoryError as error:
                if job.is_root:
                    _record_issue(issues, relay, job.root, job.path, error)
                    return
                raise
            except WindowsDeviceError as error:
                _record_issue(issues, relay, job.root, job.path, error)
                return
        if stop.is_set():
            raise _StopWalkError

        def on_error(error: OSError) -> None:
            if stop.is_set():
                raise _StopWalkError
            path = PureWindowsPath(error.filename) if error.filename else job.path
            _record_issue(issues, relay, job.root, path, error)

        def close_deeper(depth: int) -> None:
            while dynamic and dynamic[-1][0] >= depth:
                _win32.close_quietly(dynamic.pop()[1])

        walk_root = Path(str(job.path))
        for raw_dirpath, dirnames, filenames in walk_root.walk(
            top_down=True,
            on_error=on_error,
            follow_symlinks=False,
        ):
            if stop.is_set():
                raise _StopWalkError
            dirpath = PureWindowsPath(raw_dirpath)
            depth = len(dirpath.parts)
            close_deeper(depth)
            if dirpath != job.path:
                pending = preopened.pop(path_key(DeviceKind.WINDOWS, str(dirpath)), None)
                if pending is None:
                    try:
                        dynamic.append((depth, _paths.open_directory(dirpath)))
                    except (WindowsDeviceError, OSError) as error:
                        _record_issue(issues, relay, job.root, dirpath, error)
                        dirnames[:] = []
                        continue
                else:
                    dynamic.append(pending)
            if relay is not None:
                relay.record_directory(job.root, dirpath)

            safe_dirnames: list[str] = []
            for name in sorted(dirnames):
                if stop.is_set():
                    raise _StopWalkError
                child = dirpath / name
                if _paths.is_excluded(device, child):
                    continue
                try:
                    child_handle = _paths.open_directory(child)
                except (WindowsDeviceError, OSError) as error:
                    _record_issue(issues, relay, job.root, child, error)
                    continue
                preopened[path_key(DeviceKind.WINDOWS, str(child))] = (len(child.parts), child_handle)
                safe_dirnames.append(name)
            dirnames[:] = safe_dirnames

            for name in sorted(filenames):
                if stop.is_set():
                    raise _StopWalkError
                file_path = dirpath / name
                if _paths.is_excluded(device, file_path):
                    continue
                fact = _observe_file(file_path, with_facts=with_facts, issues=issues, relay=relay, root=job.root)
                if fact is None:
                    continue
                facts.append(fact)
                if relay is not None:
                    relay.record_file(job.root, file_path)
    finally:
        _win32.close_all_quietly([handle for _, handle in dynamic])
        _win32.close_all_quietly([handle for _, handle in preopened.values()])
        _win32.close_all_quietly(target_chain)
        _win32.close_all_quietly(root_chain)


def _observe_file(
    path: PureWindowsPath,
    *,
    with_facts: bool,
    issues: list[ScanIssue],
    relay: _ProgressRelay | None,
    root: PureWindowsPath,
) -> FileFact | None:
    if with_facts:
        try:
            handle, info = _paths.open_regular_file(
                path,
                access=_win32.FILE_READ_ATTRIBUTES | _win32.SYNCHRONIZE,
                share=_win32.FILE_SHARE_READ,
            )
        except (WindowsDeviceError, OSError) as error:
            _record_issue(issues, relay, root, path, error)
            return None
        try:
            return FileFact(path=path, size=info.size, modified_at=info.modified_at)
        finally:
            _win32.close_quietly(handle)
    try:
        value = os.stat(path, follow_symlinks=False)
    except OSError as error:
        _record_issue(issues, relay, root, path, error)
        return None
    if _is_reparse(value):
        _record_issue(
            issues,
            relay,
            root,
            path,
            DeviceUnsafePathError(f"reparse point is not allowed: {path}"),
        )
        return None
    if not stat.S_ISREG(value.st_mode):
        _record_issue(issues, relay, root, path, DeviceNotAFileError(f"not a regular file: {path}"))
        return None
    return FileFact(path=path, size=value.st_size, modified_at=_mtime_from_stat(value))


def _merge(outcomes: Sequence[_JobOutcome]) -> ScanOutcome:
    facts: dict[str, FileFact] = {}
    issues: dict[tuple[str, str, str], ScanIssue] = {}
    for outcome in outcomes:
        for fact in outcome.facts:
            facts.setdefault(path_key(DeviceKind.WINDOWS, str(fact.path)), fact)
        for issue in outcome.issues:
            key = (path_key(DeviceKind.WINDOWS, issue.path), issue.kind.value, issue.message)
            issues.setdefault(key, issue)
    ordered_facts = tuple(sorted(facts.values(), key=lambda fact: _paths.path_sort_key(fact.path)))
    ordered_issues = tuple(
        sorted(
            issues.values(),
            key=lambda issue: (_paths.path_sort_key(PureWindowsPath(issue.path)), issue.kind.value, issue.message),
        )
    )
    return ScanOutcome(facts=ordered_facts, issues=ordered_issues)


def _observe_locations_worker(
    device: Device,
    paths: Sequence[PureWindowsPath],
    stop: threading.Event,
    relay: _ProgressRelay | None,
) -> ScanOutcome:
    facts: list[FileFact] = []
    issues: list[ScanIssue] = []
    for path in paths:
        if stop.is_set():
            break
        root = _paths.matching_root(device, path)
        progress_root = PureWindowsPath(root.raw) if root is not None else path
        try:
            handle, info, chain = _paths.open_device_file(
                device,
                path,
                access=_win32.FILE_READ_ATTRIBUTES | _win32.SYNCHRONIZE,
                share=_win32.FILE_SHARE_READ,
            )
        except DeviceNotFoundError as error:
            if isinstance(error, DeviceRootUnavailableError):
                _record_issue(issues, relay, progress_root, path, error)
            continue
        except (WindowsDeviceError, OSError) as error:
            _record_issue(issues, relay, progress_root, path, error)
            continue
        try:
            facts.append(FileFact(path=path, size=info.size, modified_at=info.modified_at))
        finally:
            _win32.close_quietly(handle)
            _win32.close_all_quietly(chain)
        if relay is not None:
            relay.record_file(progress_root, path)
    return ScanOutcome(facts=tuple(facts), issues=tuple(issues))


async def observe_locations(
    device: Device,
    paths: Sequence[PureWindowsPath],
    *,
    on_progress: ScanProgressCallback | None,
    progress_interval: float,
) -> ScanOutcome:
    """Observe explicit file locations, keeping absent paths as a successful result."""
    stop = threading.Event()
    relay: _ProgressRelay | None = None
    try:
        if on_progress is not None:
            await on_progress(ScanProgress(phase=ScanPhase.STARTED))
            relay = _ProgressRelay(on_progress, stop, progress_interval)
        outcome = await run_blocking(lambda stop_event: _observe_locations_worker(device, paths, stop_event, relay))
        if relay is not None:
            await relay.close()
        if on_progress is not None:
            await on_progress(
                ScanProgress(
                    phase=ScanPhase.COMPLETED,
                    directories=0,
                    files=len(outcome.facts),
                    issues=len(outcome.issues),
                    complete=not outcome.issues,
                )
            )
        return outcome
    except asyncio.CancelledError:
        stop.set()
        await _abort_relay(relay)
        if on_progress is not None:
            counts = relay.counts() if relay is not None else _Counts(0, 0, 0)
            with contextlib.suppress(BaseException):
                await on_progress(
                    ScanProgress(
                        phase=ScanPhase.CANCELLED,
                        directories=counts.directories,
                        files=counts.files,
                        issues=counts.issues,
                        complete=False,
                    )
                )
        raise
    except BaseException:
        stop.set()
        await _abort_relay(relay)
        if on_progress is not None:
            counts = relay.counts() if relay is not None else _Counts(0, 0, 0)
            with contextlib.suppress(BaseException):
                await on_progress(
                    ScanProgress(
                        phase=ScanPhase.FAILED,
                        directories=counts.directories,
                        files=counts.files,
                        issues=counts.issues,
                        complete=False,
                    )
                )
        raise
    finally:
        stop.set()
        await _abort_relay(relay)


async def _abort_relay(relay: _ProgressRelay | None) -> None:
    if relay is not None:
        with contextlib.suppress(BaseException):
            await relay.abort()


async def _run_job(
    executor: ThreadPoolExecutor,
    job: ScanJob,
    device: Device,
    *,
    with_facts: bool,
    stop: threading.Event,
    relay: _ProgressRelay | None,
    outcomes: dict[str, _JobOutcome],
    collected: list[_JobOutcome],
) -> None:
    future = executor.submit(_walk_job, job, device, with_facts=with_facts, stop=stop, relay=relay)
    outcome = await asyncio.wrap_future(future)
    if outcome.fatal is not None:
        raise outcome.fatal
    outcomes[path_key(DeviceKind.WINDOWS, str(job.path))] = outcome
    collected.append(outcome)


async def scan_jobs(
    device: Device,
    jobs: Sequence[ScanJob],
    *,
    with_facts: bool,
    on_progress: ScanProgressCallback | None,
    scan_workers: int,
    progress_interval: float,
) -> ScanOutcome:
    """Observe all jobs with bounded parallelism and coalesced progress."""
    stop = threading.Event()
    relay: _ProgressRelay | None = None
    executor: ThreadPoolExecutor | None = None
    counts = _Counts(0, 0, 0)

    def current_counts() -> _Counts:
        return relay.counts() if relay is not None else counts

    try:
        if on_progress is not None:
            await on_progress(ScanProgress(phase=ScanPhase.STARTED))
            relay = _ProgressRelay(on_progress, stop, progress_interval)
        executor = ThreadPoolExecutor(max_workers=scan_workers, thread_name_prefix="syncope-fs-scan")
        primary, fallbacks = _plan_jobs(jobs)
        outcomes: dict[str, _JobOutcome] = {}
        collected: list[_JobOutcome] = []
        async with asyncio.TaskGroup() as group:
            for job in primary:
                group.create_task(
                    _run_job(
                        executor,
                        job,
                        device,
                        with_facts=with_facts,
                        stop=stop,
                        relay=relay,
                        outcomes=outcomes,
                        collected=collected,
                    )
                )
        if not stop.is_set():
            pending = [
                job for job, covering in fallbacks if covering not in outcomes or bool(outcomes[covering].issues)
            ]
            if pending:
                async with asyncio.TaskGroup() as group:
                    for job in pending:
                        group.create_task(
                            _run_job(
                                executor,
                                job,
                                device,
                                with_facts=with_facts,
                                stop=stop,
                                relay=relay,
                                outcomes=outcomes,
                                collected=collected,
                            )
                        )
        if relay is not None:
            await relay.close()
            counts = relay.counts()
        merged = _merge(collected)
        if on_progress is not None:
            await on_progress(
                ScanProgress(
                    phase=ScanPhase.COMPLETED,
                    directories=counts.directories,
                    files=len(merged.facts),
                    issues=len(merged.issues),
                    complete=not merged.issues,
                )
            )
        return merged
    except asyncio.CancelledError:
        stop.set()
        await _abort_relay(relay)
        if on_progress is not None:
            current = current_counts()
            with contextlib.suppress(BaseException):
                await on_progress(
                    ScanProgress(
                        phase=ScanPhase.CANCELLED,
                        directories=current.directories,
                        files=current.files,
                        issues=current.issues,
                        complete=False,
                    )
                )
        raise
    except BaseException:
        stop.set()
        await _abort_relay(relay)
        if on_progress is not None:
            current = current_counts()
            with contextlib.suppress(BaseException):
                await on_progress(
                    ScanProgress(
                        phase=ScanPhase.FAILED,
                        directories=current.directories,
                        files=current.files,
                        issues=current.issues,
                        complete=False,
                    )
                )
        raise
    finally:
        stop.set()
        await _abort_relay(relay)
        if executor is not None:
            await shutdown_executor(executor, suppress_errors=sys.exc_info()[0] is not None)
