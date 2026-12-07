"""Windows scan jobs, facts and planning."""

from __future__ import annotations

import os
import stat
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PureWindowsPath

from syncope.domain.devices.models import DeviceKind, path_key
from syncope.domain.devices.scan import (
    ScanIssue,
    ScanIssueKind,
)
from syncope.infra.fs.errors import (
    DeviceAccessError,
    DeviceNotADirectoryError,
    DeviceNotAFileError,
    DeviceNotFoundError,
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
