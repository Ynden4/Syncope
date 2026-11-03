"""Single-pass observation engine for Windows device roots."""

from __future__ import annotations

import asyncio
import contextlib
import os
import stat
import sys
import threading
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
from syncope.infra._namespace import is_reserved_service_name
from syncope.infra._progress import ProgressCounts, ProgressRelay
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
from syncope.infra.fs.windows import _paths, _win32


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
class _JobOutcome:
    facts: tuple[FileFact, ...]
    issues: tuple[ScanIssue, ...]
    fatal: BaseException | None = None


class _StopWalkError(Exception):
    """Internal cooperative stop signal for a worker."""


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
    relay: ProgressRelay | None,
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
    relay: ProgressRelay | None,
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
    relay: ProgressRelay | None,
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
                if is_reserved_service_name(name):
                    continue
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
                if is_reserved_service_name(name):
                    continue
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
    relay: ProgressRelay | None,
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


def _check_root(job: ScanJob) -> ScanIssue | None:
    """Pin a managed root without walking its tree."""
    chain: list[_win32.Handle] = []
    try:
        chain = _paths.pin_device_root(job.root)
    except (WindowsDeviceError, OSError) as error:
        return issue_from_error(job.root, error)
    finally:
        _win32.close_all_quietly(chain)
    return None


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
    relay: ProgressRelay | None,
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
    relay: ProgressRelay | None = None
    try:
        if on_progress is not None:
            await on_progress(ScanProgress(phase=ScanPhase.STARTED))
            relay = ProgressRelay(
                on_progress, stop, progress_interval, normalize_path=lambda path: path_key(DeviceKind.WINDOWS, path)
            )
        outcome = await run_blocking(
            lambda stop_event: _observe_locations_worker(device, paths, stop_event, relay),
            stop=stop,
        )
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
            counts = relay.counts() if relay is not None else ProgressCounts(0, 0, 0)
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
            counts = relay.counts() if relay is not None else ProgressCounts(0, 0, 0)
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


async def _abort_relay(relay: ProgressRelay | None) -> None:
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
    relay: ProgressRelay | None,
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
    relay: ProgressRelay | None = None
    executor: ThreadPoolExecutor | None = None
    counts = ProgressCounts(0, 0, 0)

    def current_counts() -> ProgressCounts:
        return relay.counts() if relay is not None else counts

    try:
        if on_progress is not None:
            await on_progress(ScanProgress(phase=ScanPhase.STARTED))
            relay = ProgressRelay(
                on_progress, stop, progress_interval, normalize_path=lambda path: path_key(DeviceKind.WINDOWS, path)
            )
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
            covered_roots = [
                job
                for job, covering in fallbacks
                if job.is_root and job not in pending and covering in outcomes and not outcomes[covering].issues
            ]
            if covered_roots:
                checks = [asyncio.wrap_future(executor.submit(_check_root, job)) for job in covered_roots]
                for job, issue in zip(covered_roots, await asyncio.gather(*checks), strict=True):
                    if issue is not None:
                        collected.append(_JobOutcome((), (issue,)))
                        if relay is not None:
                            relay.record_issue(job.root, job.root)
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
