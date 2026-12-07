"""Single-pass observation engine for Windows device roots.

Implementation is split into job planning, walking and explicit-location
modules; this module keeps `scan_jobs` and the historical import surface.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor

from syncope.domain.devices.models import Device, DeviceKind, path_key
from syncope.domain.devices.scan import (
    ScanPhase,
    ScanProgress,
    ScanProgressCallback,
)
from syncope.infra._progress import ProgressCounts, ProgressRelay, abort_relay
from syncope.infra.fs._runtime import shutdown_executor
from syncope.infra.fs.windows._scan_jobs import FileFact as FileFact
from syncope.infra.fs.windows._scan_jobs import ScanJob as ScanJob
from syncope.infra.fs.windows._scan_jobs import ScanOutcome as ScanOutcome
from syncope.infra.fs.windows._scan_jobs import _JobOutcome, _plan_jobs
from syncope.infra.fs.windows._scan_jobs import issue_from_error as issue_from_error
from syncope.infra.fs.windows._scan_jobs import normalize_jobs as normalize_jobs
from syncope.infra.fs.windows._scan_jobs import precheck_targets as precheck_targets
from syncope.infra.fs.windows._scan_locations import _run_job
from syncope.infra.fs.windows._scan_locations import observe_locations as observe_locations
from syncope.infra.fs.windows._scan_walk import _check_root, _merge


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
        if executor is not None:
            await shutdown_executor(executor, suppress_errors=sys.exc_info()[0] is not None)
