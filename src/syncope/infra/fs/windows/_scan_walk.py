"""Recursive Windows directory walking and merging."""

from __future__ import annotations

import os
import stat
import threading
from collections.abc import Sequence
from pathlib import Path, PureWindowsPath

from syncope.domain.devices.models import Device, DeviceKind, path_key
from syncope.domain.devices.scan import (
    ScanIssue,
)
from syncope.infra._namespace import is_reserved_service_name
from syncope.infra._progress import ProgressRelay
from syncope.infra.fs.errors import (
    DeviceNotADirectoryError,
    DeviceNotAFileError,
    DeviceNotFoundError,
    DeviceUnsafePathError,
    WindowsDeviceError,
    _StopWalkError,
)
from syncope.infra.fs.windows import _paths, _win32
from syncope.infra.fs.windows._scan_jobs import (
    FileFact,
    ScanJob,
    ScanOutcome,
    _is_reparse,
    _JobOutcome,
    _mtime_from_stat,
    issue_from_error,
)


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
