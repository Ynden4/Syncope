"""Recursive Android directory walking and result merging."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from syncope.domain.devices.models import Device, DeviceKind, path_key
from syncope.domain.devices.scan import ScanIssue, ScanIssueKind
from syncope.infra._namespace import is_reserved_service_name
from syncope.infra._progress import ProgressRelay
from syncope.infra.adb._client import AdbGateway
from syncope.infra.adb._paths import (
    AndroidPathMap,
    ensure_parent_chain,
    is_excluded,
    path_sort_key,
    verify_root,
)
from syncope.infra.adb._scan_jobs import FileFact, ScanJob, ScanOutcome, _fact, _JobOutcome, issue_from_error
from syncope.infra.adb._shell import directory_mode, symlink_mode
from syncope.infra.adb.errors import (
    AdbDeviceError,
    AdbNotADirectoryError,
    AdbNotFoundError,
    AdbTransportError,
    AdbUnsafePathError,
)

_ANDROID_KIND = DeviceKind.ANDROID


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
