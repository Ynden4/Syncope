"""Explicit Windows file-location observation."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import PureWindowsPath

from syncope.domain.devices.models import Device, DeviceKind, path_key
from syncope.domain.devices.scan import (
    ScanIssue,
    ScanPhase,
    ScanProgress,
    ScanProgressCallback,
)
from syncope.infra._progress import ProgressCounts, ProgressRelay, abort_relay
from syncope.infra.fs._runtime import run_blocking
from syncope.infra.fs.errors import (
    DeviceNotFoundError,
    DeviceRootUnavailableError,
    WindowsDeviceError,
)
from syncope.infra.fs.windows import _paths, _win32
from syncope.infra.fs.windows._scan_jobs import FileFact, ScanJob, ScanOutcome, _JobOutcome
from syncope.infra.fs.windows._scan_walk import _record_issue, _walk_job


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
        await abort_relay(relay)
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
        await abort_relay(relay)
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
        await abort_relay(relay)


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
