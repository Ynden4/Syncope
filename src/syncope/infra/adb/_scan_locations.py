"""Observation of explicit Android file locations."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Sequence
from pathlib import PurePosixPath

from syncope.domain.devices.models import Device, DeviceKind
from syncope.domain.devices.scan import (
    ScanIssue,
    ScanIssueKind,
    ScanPhase,
    ScanProgress,
    ScanProgressCallback,
)
from syncope.infra._progress import ProgressCounts, ProgressRelay, abort_relay
from syncope.infra.adb._client import AdbGateway
from syncope.infra.adb._paths import (
    AndroidPathMap,
    ensure_parent_chain,
    matching_root,
    verify_root,
)
from syncope.infra.adb._scan_jobs import (
    FileFact,
    ScanJob,
    ScanOutcome,
    _JobOutcome,
    issue_from_error,
)
from syncope.infra.adb._scan_walk import _merge
from syncope.infra.adb._shell import symlink_mode
from syncope.infra.adb.errors import (
    AdbAccessError,
    AdbDeviceError,
    AdbNotAFileError,
    AdbNotFoundError,
    AdbTransportError,
    AdbUnsafePathError,
)

_ANDROID_KIND = DeviceKind.ANDROID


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
        await abort_relay(relay)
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
        await abort_relay(relay)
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
        await abort_relay(relay)
