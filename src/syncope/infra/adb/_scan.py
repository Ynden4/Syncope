"""Observation engine for Android managed roots."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath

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
from syncope.infra.adb._client import AdbGateway, RemoteDirEntry
from syncope.infra.adb._paths import (
    AndroidPathMap,
    ensure_parent_chain,
    is_excluded,
    matching_root,
    path_sort_key,
    verify_root,
)
from syncope.infra.adb._shell import directory_mode, symlink_mode
from syncope.infra.adb.errors import (
    AdbAccessError,
    AdbDeviceError,
    AdbNotADirectoryError,
    AdbNotAFileError,
    AdbNotFoundError,
    AdbTransportError,
    AdbUnsafePathError,
)

_ANDROID_KIND = DeviceKind.ANDROID


@dataclass(frozen=True, slots=True)
class ScanJob:
    """One configured subtree and its resolved physical target."""

    root: PurePosixPath
    path: PurePosixPath
    physical_root: PurePosixPath
    physical_path: PurePosixPath
    is_root: bool


@dataclass(frozen=True, slots=True)
class FileFact:
    """Observed regular Android file in configured path space."""

    path: PurePosixPath
    size: int
    modified_at: datetime
    dev: int | None
    ino: int | None


@dataclass(frozen=True, slots=True)
class ScanOutcome:
    """Merged observation of all jobs."""

    facts: tuple[FileFact, ...]
    issues: tuple[ScanIssue, ...]


@dataclass(frozen=True, slots=True)
class _JobOutcome:
    """Facts and issues produced by one scan job."""

    facts: tuple[FileFact, ...]
    issues: tuple[ScanIssue, ...]
    fatal: BaseException | None = None


def issue_from_error(path: str, error: BaseException) -> ScanIssue:
    """Convert an expected Android failure into a scan issue."""
    if isinstance(error, AdbAccessError):
        kind = ScanIssueKind.ACCESS_DENIED
    elif isinstance(error, AdbNotFoundError):
        kind = ScanIssueKind.NOT_FOUND
    elif isinstance(error, AdbUnsafePathError):
        kind = ScanIssueKind.UNSAFE_OBJECT
    elif isinstance(error, (AdbNotAFileError, AdbNotADirectoryError)):
        kind = ScanIssueKind.UNSUPPORTED_OBJECT
    elif isinstance(error, AdbDeviceError):
        kind = ScanIssueKind.IO_ERROR
    else:
        kind = ScanIssueKind.IO_ERROR
    return ScanIssue(path=path, kind=kind, message=str(error))


def _fact(path: PurePosixPath, entry: RemoteDirEntry) -> FileFact:
    """Convert one sync directory entry into a configured-path fact."""
    return FileFact(
        path=path,
        size=entry.stat.size,
        modified_at=entry.stat.modified_at,
        dev=entry.stat.dev,
        ino=entry.stat.ino,
    )


def build_jobs(
    device: Device,
    path_map: AndroidPathMap,
    paths: Sequence[PurePosixPath],
    mapping: dict[str, PurePosixPath | None],
) -> tuple[tuple[ScanJob, ...], tuple[ScanIssue, ...]]:
    """Build jobs for configured paths, reporting roots without a physical mapping."""
    jobs: list[ScanJob] = []
    issues: list[ScanIssue] = []
    for path in paths:
        root = matching_root(device, path)
        if root is None:
            issues.append(
                ScanIssue(
                    path=str(path),
                    kind=ScanIssueKind.NOT_FOUND,
                    message="path is outside managed roots",
                )
            )
            continue
        physical_root = mapping.get(root.raw)
        if physical_root is None:
            issues.append(
                ScanIssue(
                    path=str(path),
                    kind=ScanIssueKind.NOT_FOUND,
                    message=f"device root is unavailable: {root.raw}",
                )
            )
            continue
        jobs.append(
            ScanJob(
                root=PurePosixPath(root.raw),
                path=path,
                physical_root=physical_root,
                physical_path=path_map.physical(path, mapping),
                is_root=path == PurePosixPath(root.raw),
            )
        )
    return tuple(jobs), tuple(issues)


def plan_jobs(jobs: Sequence[ScanJob]) -> tuple[tuple[ScanJob, ...], tuple[tuple[ScanJob, str], ...]]:
    """Split nested jobs into fallbacks used when a covering job is incomplete."""
    unique: dict[str, ScanJob] = {}
    for job in jobs:
        unique.setdefault(path_key(_ANDROID_KIND, str(job.path)), job)
    ordered = sorted(unique.values(), key=lambda job: (len(job.path.parts), path_sort_key(job.path)))
    primary: list[ScanJob] = []
    fallbacks: list[tuple[ScanJob, str]] = []
    for job in ordered:
        covering = next(
            (
                parent
                for parent in primary
                if job.path.is_relative_to(parent.path) and job.physical_path.is_relative_to(parent.physical_path)
            ),
            None,
        )
        if covering is None:
            primary.append(job)
        else:
            fallbacks.append((job, path_key(_ANDROID_KIND, str(covering.path))))
    return tuple(primary), tuple(sorted(fallbacks, key=lambda item: path_sort_key(item[0].path)))


@dataclass(frozen=True, slots=True)
class _ListResult:
    """One directory listing classified into children, facts and issues."""

    children: tuple[tuple[PurePosixPath, PurePosixPath], ...]
    facts: tuple[FileFact, ...]
    issues: tuple[ScanIssue, ...]


async def _list_one(
    gateway: AdbGateway,
    job: ScanJob,
    physical_dir: PurePosixPath,
    configured_dir: PurePosixPath,
    device: Device,
    stop: threading.Event,
    relay: ProgressRelay | None,
) -> _ListResult:
    """List one directory and classify every entry without a second stat."""
    listing = await gateway.listdir(str(physical_dir))
    if listing is None:
        raise AdbNotFoundError(f"directory disappeared during scan: {configured_dir}")
    if stop.is_set():
        return _ListResult((), (), ())
    if relay is not None:
        relay.record_directory(str(job.root), str(configured_dir))
    children: list[tuple[PurePosixPath, PurePosixPath]] = []
    facts: list[FileFact] = []
    issues: list[ScanIssue] = []
    if listing.error is not None:
        issues.append(issue_from_error(str(configured_dir), listing.error))
        if relay is not None:
            relay.record_issue(str(job.root), str(configured_dir))
    if not listing.complete:
        issues.append(
            ScanIssue(
                path=str(configured_dir),
                kind=ScanIssueKind.IO_ERROR,
                message=listing.reason or "directory listing completeness is unconfirmed",
            )
        )
        if relay is not None:
            relay.record_issue(str(job.root), str(configured_dir))
    for entry in listing.entries:
        name = entry.name
        if not name or "/" in name or any(ord(char) < 32 or 0xDC80 <= ord(char) <= 0xDCFF for char in name):
            issue = ScanIssue(
                path=str(configured_dir),
                kind=ScanIssueKind.UNSUPPORTED_OBJECT,
                message=f"unrepresentable file name: {name!r}",
            )
            issues.append(issue)
            if relay is not None:
                relay.record_issue(str(job.root), str(configured_dir))
            continue
        if is_reserved_service_name(name):
            continue
        configured_child = configured_dir / name
        if is_excluded(device, configured_child):
            continue
        if symlink_mode(entry.stat.mode):
            issues.append(
                ScanIssue(
                    path=str(configured_child),
                    kind=ScanIssueKind.UNSAFE_OBJECT,
                    message=f"symlink is not allowed: {configured_child}",
                )
            )
            if relay is not None:
                relay.record_issue(str(job.root), str(configured_child))
            continue
        if directory_mode(entry.stat.mode):
            children.append((physical_dir / name, configured_child))
        elif entry.stat.is_regular:
            facts.append(_fact(configured_child, entry))
            if relay is not None:
                relay.record_file(str(job.root), str(configured_child))
        else:
            issues.append(
                ScanIssue(
                    path=str(configured_child),
                    kind=ScanIssueKind.UNSUPPORTED_OBJECT,
                    message=f"not a regular file or directory: {configured_child}",
                )
            )
            if relay is not None:
                relay.record_issue(str(job.root), str(configured_child))
    return _ListResult(tuple(children), tuple(facts), tuple(issues))


async def _walk_job(
    gateway: AdbGateway,
    job: ScanJob,
    device: Device,
    path_map: AndroidPathMap,
    *,
    stop: threading.Event,
    relay: ProgressRelay | None,
    scan_workers: int,
) -> _JobOutcome:
    """Walk one configured subtree and collect facts until completion or stop."""
    facts: list[FileFact] = []
    issues: list[ScanIssue] = []
    try:
        await ensure_parent_chain(gateway, job.physical_root, job.physical_path, create=False)
        leaf = await gateway.stat(str(job.physical_path))
    except AdbNotFoundError:
        try:
            await verify_root(gateway, device, path_map, job.path, job.physical_root)
        except AdbTransportError as error:
            stop.set()
            issues.append(issue_from_error(str(job.root), error))
            return _JobOutcome((), tuple(issues))
        except AdbDeviceError as error:
            issues.append(issue_from_error(str(job.root), error))
            return _JobOutcome((), tuple(issues))
        return _JobOutcome((), tuple(issues))
    except AdbTransportError as error:
        stop.set()
        issues.append(issue_from_error(str(job.path), error))
        return _JobOutcome((), tuple(issues))
    except AdbDeviceError as error:
        issues.append(issue_from_error(str(job.path), error))
        return _JobOutcome((), tuple(issues))
    if leaf is None:
        try:
            await verify_root(gateway, device, path_map, job.path, job.physical_root)
        except AdbTransportError as error:
            stop.set()
            issues.append(issue_from_error(str(job.root), error))
            return _JobOutcome((), tuple(issues))
        except AdbDeviceError as error:
            issues.append(issue_from_error(str(job.root), error))
            return _JobOutcome((), tuple(issues))
        return _JobOutcome((), tuple(issues))
    if symlink_mode(leaf.mode):
        issues.append(issue_from_error(str(job.path), AdbUnsafePathError(f"symlink is not allowed: {job.path}")))
        return _JobOutcome((), tuple(issues))
    if not leaf.is_directory:
        issues.append(issue_from_error(str(job.path), AdbNotADirectoryError(f"not a directory: {job.path}")))
        return _JobOutcome((), tuple(issues))

    pending: dict[str, tuple[PurePosixPath, PurePosixPath]] = {
        path_key(_ANDROID_KIND, str(job.physical_path)): (job.physical_path, job.path)
    }
    transport_failed = False
    while pending and not stop.is_set():
        batch: list[tuple[PurePosixPath, PurePosixPath]] = []
        for key in list(pending):
            batch.append(pending.pop(key))
            if len(batch) >= scan_workers:
                break
        results = await asyncio.gather(
            *(
                _list_one(gateway, job, physical_dir, configured_dir, device, stop, relay)
                for physical_dir, configured_dir in batch
            ),
            return_exceptions=True,
        )
        for (_, configured_dir), result in zip(batch, results, strict=True):
            if isinstance(result, AdbTransportError):
                stop.set()
                transport_failed = True
                issues.append(issue_from_error(str(configured_dir), result))
                break
            if isinstance(result, BaseException):
                issues.append(issue_from_error(str(configured_dir), result))
                continue
            facts.extend(result.facts)
            issues.extend(result.issues)
            for child_physical, child_configured in result.children:
                key = path_key(_ANDROID_KIND, str(child_physical))
                pending.setdefault(key, (child_physical, child_configured))
    if transport_failed:
        issues.append(
            ScanIssue(
                path=str(job.root),
                kind=ScanIssueKind.IO_ERROR,
                message="scan stopped after a transport failure",
            )
        )
    return _JobOutcome(tuple(facts), tuple(issues))


def _merge(outcomes: Sequence[_JobOutcome]) -> ScanOutcome:
    """Deduplicate and deterministically order facts and issues."""
    facts: dict[str, FileFact] = {}
    issues: dict[tuple[str, str, str], ScanIssue] = {}
    for outcome in outcomes:
        for fact in outcome.facts:
            facts.setdefault(path_key(_ANDROID_KIND, str(fact.path)), fact)
        for issue in outcome.issues:
            key = (path_key(_ANDROID_KIND, issue.path), issue.kind.value, issue.message)
            issues.setdefault(key, issue)
    ordered_facts = tuple(sorted(facts.values(), key=lambda fact: path_sort_key(fact.path)))
    ordered_issues = tuple(
        sorted(
            issues.values(),
            key=lambda issue: (path_sort_key(PurePosixPath(issue.path)), issue.kind.value, issue.message),
        )
    )
    return ScanOutcome(facts=ordered_facts, issues=ordered_issues)


async def _abort_relay(relay: ProgressRelay | None) -> None:
    """Stop a progress relay without masking the primary outcome."""
    if relay is not None:
        with contextlib.suppress(BaseException):
            await relay.abort()


async def _check_root_job(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    job: ScanJob,
) -> ScanIssue | None:
    """Verify a requested managed root that a successful parent walk covered."""
    try:
        await verify_root(gateway, device, path_map, job.path, job.physical_root)
    except AdbDeviceError as error:
        return issue_from_error(str(job.root), error)
    return None


async def scan_jobs(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    jobs: Sequence[ScanJob],
    *,
    on_progress: ScanProgressCallback | None,
    scan_workers: int,
    progress_interval: float,
    initial_issues: Sequence[ScanIssue] = (),
) -> ScanOutcome:
    """Observe all jobs with bounded per-directory concurrency and coalesced progress."""
    stop = threading.Event()
    relay: ProgressRelay | None = None
    counts = ProgressCounts(0, 0, 0)
    outcomes: list[_JobOutcome] = []

    def current_counts() -> ProgressCounts:
        return relay.counts() if relay is not None else counts

    try:
        if on_progress is not None:
            await on_progress(ScanProgress(phase=ScanPhase.STARTED))
            relay = ProgressRelay(on_progress, stop, progress_interval)
        primary, fallbacks = plan_jobs(jobs)
        completed: dict[str, _JobOutcome] = {}
        async with asyncio.TaskGroup() as group:
            tasks = {}
            for job in primary:
                task = group.create_task(
                    _walk_job(
                        gateway,
                        job,
                        device,
                        path_map,
                        stop=stop,
                        relay=relay,
                        scan_workers=scan_workers,
                    )
                )
                tasks[path_key(_ANDROID_KIND, str(job.path))] = task
        for key, task in tasks.items():
            outcome = task.result()
            completed[key] = outcome
            outcomes.append(outcome)
        if not stop.is_set():
            pending = [
                job for job, covering in fallbacks if covering not in completed or bool(completed[covering].issues)
            ]
            if pending:
                async with asyncio.TaskGroup() as group:
                    tasks = {
                        path_key(_ANDROID_KIND, str(job.path)): group.create_task(
                            _walk_job(
                                gateway,
                                job,
                                device,
                                path_map,
                                stop=stop,
                                relay=relay,
                                scan_workers=scan_workers,
                            )
                        )
                        for job in pending
                    }
                for task in tasks.values():
                    outcomes.append(task.result())
            covered_roots = [
                job
                for job, covering in fallbacks
                if job.is_root and job not in pending and covering in completed and not completed[covering].issues
            ]
            for job in covered_roots:
                issue = await _check_root_job(gateway, device, path_map, job)
                if issue is not None:
                    outcomes.append(_JobOutcome((), (issue,)))
                    if relay is not None:
                        relay.record_issue(str(job.root), str(job.root))
        if relay is not None:
            await relay.close()
            counts = relay.counts()
        merged = _merge(outcomes)
        if initial_issues:
            merged = _merge(
                [
                    *outcomes,
                    _JobOutcome((), tuple(initial_issues)),
                ]
            )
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


async def observe_locations(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    paths: Sequence[PurePosixPath],
    mapping: dict[str, PurePosixPath | None],
    *,
    on_progress: ScanProgressCallback | None,
    progress_interval: float,
) -> ScanOutcome:
    """Observe explicit file locations, keeping absent paths as successful observations."""
    stop = threading.Event()
    relay: ProgressRelay | None = None
    facts: list[FileFact] = []
    issues: list[ScanIssue] = []
    try:
        if on_progress is not None:
            await on_progress(ScanProgress(phase=ScanPhase.STARTED))
            relay = ProgressRelay(on_progress, stop, progress_interval)
        for path in paths:
            if stop.is_set():
                break
            root = matching_root(device, path)
            physical_root = mapping.get(root.raw) if root is not None else None
            if root is None or physical_root is None:
                issues.append(
                    ScanIssue(
                        path=str(path),
                        kind=ScanIssueKind.NOT_FOUND,
                        message=f"device root is unavailable: {path}",
                    )
                )
                if relay is not None:
                    relay.record_issue(str(path), str(path))
                continue
            try:
                physical = path_map.physical(path, mapping)
                await ensure_parent_chain(gateway, physical_root, physical, create=False)
                leaf = await gateway.stat(str(physical))
            except AdbAccessError as error:
                issues.append(issue_from_error(str(path), error))
                if relay is not None:
                    relay.record_issue(str(path), str(path))
                continue
            except AdbNotFoundError:
                try:
                    await verify_root(gateway, device, path_map, path, physical_root)
                except AdbTransportError as error:
                    issues.append(issue_from_error(str(path), error))
                    if relay is not None:
                        relay.record_issue(str(path), str(path))
                    stop.set()
                    break
                except AdbDeviceError as error:
                    issues.append(issue_from_error(str(path), error))
                    if relay is not None:
                        relay.record_issue(str(path), str(path))
                continue
            except AdbTransportError as error:
                issues.append(issue_from_error(str(path), error))
                if relay is not None:
                    relay.record_issue(str(path), str(path))
                stop.set()
                break
            except AdbDeviceError as error:
                issues.append(issue_from_error(str(path), error))
                if relay is not None:
                    relay.record_issue(str(path), str(path))
                continue
            if leaf is None:
                try:
                    await verify_root(gateway, device, path_map, path, physical_root)
                except AdbTransportError as error:
                    issues.append(issue_from_error(str(path), error))
                    if relay is not None:
                        relay.record_issue(str(path), str(path))
                    stop.set()
                    break
                except AdbDeviceError as error:
                    issues.append(issue_from_error(str(path), error))
                    if relay is not None:
                        relay.record_issue(str(path), str(path))
                continue
            if symlink_mode(leaf.mode):
                issues.append(issue_from_error(str(path), AdbUnsafePathError(f"symlink is not allowed: {path}")))
                if relay is not None:
                    relay.record_issue(str(path), str(path))
                continue
            if not leaf.is_regular:
                issues.append(issue_from_error(str(path), AdbNotAFileError(f"not a regular file: {path}")))
                if relay is not None:
                    relay.record_issue(str(path), str(path))
                continue
            try:
                fact = FileFact(
                    path=path,
                    size=leaf.size,
                    modified_at=leaf.modified_at,
                    dev=leaf.dev,
                    ino=leaf.ino,
                )
            except AdbDeviceError as error:
                issues.append(issue_from_error(str(path), error))
                if relay is not None:
                    relay.record_issue(str(path), str(path))
                continue
            facts.append(fact)
            if relay is not None:
                relay.record_file(str(path), str(path))
        if relay is not None:
            await relay.close()
        outcome = _merge([_JobOutcome(tuple(facts), tuple(issues))])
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
                        directories=0,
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
                        directories=0,
                        files=counts.files,
                        issues=counts.issues,
                        complete=False,
                    )
                )
        raise
    finally:
        stop.set()
        await _abort_relay(relay)
