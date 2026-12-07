"""Bounded concurrent Android scan engine."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Sequence

from syncope.domain.devices.models import Device, DeviceKind, path_key
from syncope.domain.devices.scan import (
    ScanIssue,
    ScanPhase,
    ScanProgress,
    ScanProgressCallback,
)
from syncope.infra._progress import ProgressCounts, ProgressRelay, abort_relay
from syncope.infra.adb._client import AdbGateway
from syncope.infra.adb._paths import AndroidPathMap
from syncope.infra.adb._scan_jobs import ScanJob, ScanOutcome, _JobOutcome, plan_jobs
from syncope.infra.adb._scan_locations import _check_root_job
from syncope.infra.adb._scan_walk import _merge, _walk_job

_ANDROID_KIND = DeviceKind.ANDROID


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
        await abort_relay(relay)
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
        await abort_relay(relay)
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
        await abort_relay(relay)
