"""Scan job values and planning for Android managed roots."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath

from syncope.domain.devices.models import Device, DeviceKind, path_key
from syncope.domain.devices.scan import ScanIssue, ScanIssueKind
from syncope.infra.adb._client import RemoteDirEntry
from syncope.infra.adb._paths import AndroidPathMap, matching_root, path_sort_key
from syncope.infra.adb.errors import (
    AdbAccessError,
    AdbDeviceError,
    AdbNotADirectoryError,
    AdbNotAFileError,
    AdbNotFoundError,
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
