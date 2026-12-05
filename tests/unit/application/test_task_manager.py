"""Task manager scenarios on fake adapters: no SQL, no real I/O, no CLI."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import pytest

from factories.application import (
    FakeDevice,
    FakeJournal,
    FakeProvider,
    FakeRegistry,
    locations,
    make_entry,
    make_manager,
    make_record,
)
from syncope.application.dto.tasks import (
    PlaylistTaskProgress,
    TaskEventType,
    TaskId,
    TaskKind,
    TaskProgress,
    TaskState,
)
from syncope.application.errors import (
    DeviceBusyError,
    DeviceDisabledError,
    DeviceNotRunnableError,
    InvalidTaskTransitionError,
    TaskJournalError,
    TaskNotFoundError,
    UnknownDeviceError,
)
from syncope.domain.devices.models import DeviceId, DeviceKind
from syncope.domain.devices.scan import ScanIssue, ScanIssueKind, ScanPhase, ScanProgress, ScanResult


def setup(scan: FakeDevice | None = None, **entry_kwargs):
    journal = FakeJournal()
    entry = make_entry(**entry_kwargs)
    registry = FakeRegistry(entry)
    provider = FakeProvider()
    device = scan or FakeDevice()
    provider.devices[entry.device_id.value] = device
    manager = make_manager(journal, registry, provider)
    return journal, provider, device, manager


async def test_complete_scan_returns_entries_and_journal_summary() -> None:
    journal, provider, _, manager = setup(FakeDevice(result=ScanResult(entries=locations("pc", 3))))
    record = await manager.submit_scan(DeviceId("pc"))
    assert record.state is TaskState.PENDING
    outcome = await manager.await_result(record.task_id)

    assert outcome.record.state is TaskState.SUCCEEDED
    assert outcome.result is not None and len(outcome.result.entries) == 3
    summary = outcome.record.summary
    assert summary is not None and summary.files == 3 and summary.complete is True
    assert outcome.record.complete is True
    assert outcome.record.progress is not None and outcome.record.progress.files == 3
    assert [event.event_type for event in journal.events] == [
        TaskEventType.CREATED,
        TaskEventType.STARTED,
        TaskEventType.SUCCEEDED,
    ]
    assert provider.leases[0].closed is True
    await manager.shutdown()


async def test_partial_scan_is_success_with_warning_not_failure() -> None:
    issues = tuple(
        ScanIssue(path=rf"C:\Music\bad-{i}", kind=ScanIssueKind.ACCESS_DENIED, message="denied\nspoof")
        for i in range(150)
    )
    result = ScanResult(entries=locations("pc", 2), issues=issues)
    _, _, _, manager = setup(FakeDevice(result=result))
    record = await manager.submit_scan(DeviceId("pc"))
    outcome = await manager.await_result(record.task_id)

    assert outcome.record.state is TaskState.SUCCEEDED
    summary = outcome.record.summary
    assert summary is not None
    assert summary.complete is False and summary.issues == 150
    assert len(summary.diagnostics) == 100 and summary.dropped_diagnostics == 50
    assert "\\n" in summary.diagnostics[0].message
    await manager.shutdown()


async def test_empty_scan_is_complete() -> None:
    _, _, _, manager = setup(FakeDevice(result=ScanResult(entries=())))
    record = await manager.submit_scan(DeviceId("pc"))
    outcome = await manager.await_result(record.task_id)
    assert outcome.record.state is TaskState.SUCCEEDED
    assert outcome.record.summary is not None and outcome.record.summary.files == 0
    assert outcome.record.complete is True
    await manager.shutdown()


async def test_unknown_and_disabled_devices_create_no_task() -> None:
    journal, _, device, manager = setup()
    with pytest.raises(UnknownDeviceError):
        await manager.submit_scan(DeviceId("missing"))
    _, _, _, disabled_manager = setup(enabled=False)
    with pytest.raises(DeviceDisabledError):
        await disabled_manager.submit_scan(DeviceId("pc"))
    assert journal.records == {} and device.calls == 0
    await manager.shutdown()
    await disabled_manager.shutdown()


async def test_unsupported_platform_rejected_before_submit() -> None:
    journal, provider, device, manager = setup()
    provider.reason = "windows devices can be scanned only on Windows"
    with pytest.raises(DeviceNotRunnableError):
        await manager.submit_scan(DeviceId("pc"))
    assert journal.records == {} and device.calls == 0 and provider.calls == 0
    await manager.shutdown()


async def test_misconfigured_device_rejected() -> None:
    journal, _, device, manager = setup(config_error="no roots in directory_pairs")
    with pytest.raises(DeviceNotRunnableError):
        await manager.submit_scan(DeviceId("pc"))
    assert journal.records == {} and device.calls == 0
    await manager.shutdown()


async def test_connection_failure_is_typed_failed_task() -> None:
    _, provider, _, manager = setup()
    provider.acquire_error = RuntimeError("adb server is not running")
    record = await manager.submit_scan(DeviceId("pc"))
    outcome = await manager.await_result(record.task_id)
    assert outcome.record.state is TaskState.FAILED
    assert outcome.record.error is not None and outcome.record.error.code == "transport_unavailable"
    assert "adb server is not running" in outcome.record.error.message
    assert outcome.result is None
    await manager.shutdown()


async def test_task_lifecycle_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    _, _, _, manager = setup(FakeDevice(result=ScanResult(entries=locations("pc", 1))))
    logging.getLogger("syncope.application.tasks.submission").disabled = False
    logging.getLogger("syncope.application.tasks.lifecycle").disabled = False
    caplog.set_level(logging.INFO, logger="syncope")
    record = await manager.submit_scan(DeviceId("pc"))
    await manager.await_result(record.task_id)
    messages = [item.getMessage() for item in caplog.records if item.name.startswith("syncope")]
    task_id = record.task_id.value
    assert f"task submitted id={task_id} kind=device_scan device=pc" in messages
    assert f"task started id={task_id} kind=device_scan" in messages
    assert f"task finished id={task_id} kind=device_scan state=succeeded" in messages
    await manager.shutdown()


async def test_task_failure_is_logged_with_code(caplog: pytest.LogCaptureFixture) -> None:
    _, provider, _, manager = setup()
    provider.acquire_error = RuntimeError("adb server is not running")
    logging.getLogger("syncope.application.tasks.submission").disabled = False
    logging.getLogger("syncope.application.tasks.lifecycle").disabled = False
    caplog.set_level(logging.INFO, logger="syncope")
    record = await manager.submit_scan(DeviceId("pc"))
    await manager.await_result(record.task_id)
    messages = [item.getMessage() for item in caplog.records if item.name.startswith("syncope")]
    assert f"task failed id={record.task_id.value} kind=device_scan code=transport_unavailable" in messages
    assert all("adb server is not running" not in message for message in messages)
    await manager.shutdown()


async def test_scan_exception_marks_failed_with_scan_code() -> None:
    _, _, _, manager = setup(FakeDevice(error=OSError("disk vanished")))
    record = await manager.submit_scan(DeviceId("pc"))
    outcome = await manager.await_result(record.task_id)
    assert outcome.record.state is TaskState.FAILED
    assert outcome.record.error is not None and outcome.record.error.code == "scan_failed"
    await manager.shutdown()


async def test_cancellation_during_scan_cleans_up_transport() -> None:
    gate = asyncio.Event()
    journal, provider, device, manager = setup(FakeDevice(gate=gate))
    record = await manager.submit_scan(DeviceId("pc"))
    for _ in range(100):
        if device.calls:
            break
        await asyncio.sleep(0.01)
    first = await manager.request_cancellation(record.task_id)
    assert first.state is TaskState.CANCELLED
    assert device.cancelled is True
    assert provider.leases[0].closed is True
    # Repeated cancellation returns the current terminal state.
    again = await manager.request_cancellation(record.task_id)
    assert again.state is TaskState.CANCELLED and again.version == first.version
    types = [event.event_type for event in journal.events]
    assert TaskEventType.CANCEL_REQUESTED in types and types[-1] is TaskEventType.CANCELLED
    outcome = await manager.await_result(record.task_id)
    assert outcome.record.state is TaskState.CANCELLED and outcome.result is None
    await manager.shutdown()


async def test_cancellation_after_completion_keeps_result() -> None:
    _, _, _, manager = setup(FakeDevice(result=ScanResult(entries=locations("pc", 1))))
    record = await manager.submit_scan(DeviceId("pc"))
    outcome = await manager.await_result(record.task_id)
    cancelled = await manager.request_cancellation(record.task_id)
    assert cancelled.state is TaskState.SUCCEEDED
    assert outcome.result is not None
    await manager.shutdown()


async def test_pending_task_can_be_cancelled_before_running() -> None:
    gate = asyncio.Event()
    journal = FakeJournal()
    first = make_entry("pc")
    second = make_entry("phone", kind=DeviceKind.ANDROID)
    registry = FakeRegistry(first, second)
    provider = FakeProvider()
    blocker = FakeDevice(gate=gate)
    provider.devices["pc"] = blocker
    provider.devices["phone"] = FakeDevice()
    manager = make_manager(journal, registry, provider, max_concurrent=1)

    running = await manager.submit_scan(DeviceId("pc"))
    for _ in range(100):
        if blocker.calls:
            break
        await asyncio.sleep(0.01)
    pending = await manager.submit_scan(DeviceId("phone"))
    assert pending.state is TaskState.PENDING
    cancelled = await manager.request_cancellation(pending.task_id)
    assert cancelled.state is TaskState.CANCELLED
    assert cancelled.started_at is None
    gate.set()
    outcome = await manager.await_result(running.task_id)
    assert outcome.record.state is TaskState.SUCCEEDED
    await manager.shutdown()


async def test_second_scan_of_same_device_is_rejected() -> None:
    gate = asyncio.Event()
    _, _, _, manager = setup(FakeDevice(gate=gate))
    await manager.submit_scan(DeviceId("pc"))
    with pytest.raises(DeviceBusyError):
        await manager.submit_scan(DeviceId("pc"))
    gate.set()
    await manager.shutdown()


async def test_initial_commit_failure_never_starts_transport() -> None:
    journal, provider, device, manager = setup()
    journal.fail_on_commit(1)
    with pytest.raises(TaskJournalError):
        await manager.submit_scan(DeviceId("pc"))
    assert device.calls == 0 and provider.calls == 0 and journal.records == {}
    await manager.shutdown()


async def test_running_commit_failure_leaves_pending_and_reports_error() -> None:
    journal, provider, device, manager = setup()
    journal.fail_on_commit(2)
    record = await manager.submit_scan(DeviceId("pc"))
    with pytest.raises(TaskJournalError):
        await manager.await_result(record.task_id)
    assert device.calls == 0 and provider.calls == 0
    assert journal.records[record.task_id.value].state is TaskState.PENDING
    await manager.shutdown()


async def test_final_commit_failure_reports_journal_error_not_success() -> None:
    journal, _, device, manager = setup(FakeDevice(result=ScanResult(entries=locations("pc", 1))))
    journal.fail_on_commit(3)
    record = await manager.submit_scan(DeviceId("pc"))
    with pytest.raises(TaskJournalError):
        await manager.await_result(record.task_id)
    assert device.calls == 1
    assert journal.records[record.task_id.value].state is TaskState.RUNNING
    assert (await manager.get(record.task_id)).state is TaskState.RUNNING
    assert (await manager.get(record.task_id)).summary is None
    await manager.shutdown()


async def test_progress_commit_failure_stops_the_scan() -> None:
    journal, _, _, manager = setup(
        FakeDevice(
            result=ScanResult(entries=locations("pc", 1)),
            progress=(ScanProgress(phase=ScanPhase.RUNNING, files=1),),
        )
    )
    journal.fail_on_commit(3)  # first intermediate progress write
    record = await manager.submit_scan(DeviceId("pc"))
    with pytest.raises(TaskJournalError):
        await manager.await_result(record.task_id)
    await manager.shutdown()


async def test_high_volume_progress_is_coalesced_with_exact_final_flush() -> None:
    progress = tuple(ScanProgress(phase=ScanPhase.RUNNING, files=index) for index in range(1, 501))
    journal, _, _, manager = setup(FakeDevice(result=ScanResult(entries=locations("pc", 500)), progress=progress))
    record = await manager.submit_scan(DeviceId("pc"))
    outcome = await manager.await_result(record.task_id)
    assert outcome.record.summary is not None and outcome.record.summary.files == 500
    assert outcome.record.progress is not None and outcome.record.progress.files == 500
    assert journal.progress_writes < 100
    assert journal.max_active <= 1
    await manager.shutdown()


async def test_failing_presenter_does_not_change_the_result() -> None:
    calls = 0
    gate = asyncio.Event()

    async def presenter(progress: TaskProgress) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("presenter is broken")

    _, _, _, manager = setup(
        FakeDevice(
            gate=gate,
            result=ScanResult(entries=locations("pc", 2)),
            progress=(ScanProgress(phase=ScanPhase.RUNNING, files=1),),
        )
    )
    record = await manager.submit_scan(DeviceId("pc"), on_progress=presenter)
    for _ in range(100):
        if calls:
            break
        await asyncio.sleep(0.01)
    gate.set()
    outcome = await manager.await_result(record.task_id)
    assert outcome.record.state is TaskState.SUCCEEDED
    assert calls >= 1
    await manager.shutdown()


async def test_slow_presenter_does_not_block_transport_completion() -> None:
    seen = 0

    async def presenter(progress: TaskProgress) -> None:
        nonlocal seen
        seen += 1
        await asyncio.sleep(0.2)

    _, _, _, manager = setup(
        FakeDevice(
            result=ScanResult(entries=locations("pc", 1)),
            progress=tuple(ScanProgress(phase=ScanPhase.RUNNING, files=i) for i in range(1, 20)),
        )
    )
    record = await manager.submit_scan(DeviceId("pc"), on_progress=presenter)
    outcome = await asyncio.wait_for(manager.await_result(record.task_id), timeout=3)
    assert outcome.record.state is TaskState.SUCCEEDED
    await manager.shutdown()


async def test_recovery_interrupts_unfinished_exactly_once() -> None:
    journal, _, _, manager = setup()
    entry = make_entry()

    journal.records["old-pending"] = make_record(entry, "old-pending", TaskState.PENDING)
    journal.records["old-running"] = make_record(entry, "old-running", TaskState.RUNNING)

    recovered = await manager.recover()
    assert {record.task_id.value for record in recovered} == {"old-pending", "old-running"}
    for record in recovered:
        assert record.state is TaskState.INTERRUPTED
        assert record.error is not None and record.error.code == "executor_lost"
    assert await manager.recover() == ()
    # A repeated scan is a new task, never a resume of an interrupted one.
    outcome_record = await manager.submit_scan(DeviceId("pc"))
    outcome = await manager.await_result(outcome_record.task_id)
    assert outcome.record.state is TaskState.SUCCEEDED
    assert outcome.record.task_id.value not in {"old-pending", "old-running"}
    await manager.shutdown()


async def test_terminal_records_cannot_be_changed() -> None:

    entry = make_entry()
    record = make_record(entry, "done", TaskState.SUCCEEDED)
    with pytest.raises(InvalidTaskTransitionError):
        record.cancel(datetime.now(UTC))
    with pytest.raises(InvalidTaskTransitionError):
        record.start(datetime.now(UTC))


async def test_history_is_readable_without_full_entries() -> None:
    journal, _, _, manager = setup(FakeDevice(result=ScanResult(entries=locations("pc", 5))))
    record = await manager.submit_scan(DeviceId("pc"))
    await manager.await_result(record.task_id)
    await manager.shutdown()

    other = make_manager(journal, FakeRegistry(), FakeProvider())
    stored = await other.get(record.task_id)
    assert stored.summary is not None and stored.summary.files == 5
    assert stored.context.options.workers == 2
    page = await other.list_tasks(limit=10)
    assert [item.task_id for item in page.items] == [record.task_id]
    events = await other.journal(record.task_id)
    assert [event.sequence for event in events] == [1, 2, 3]
    assert await other.latest_scan(DeviceId("pc")) is not None
    with pytest.raises(TaskNotFoundError):
        await other.get(TaskId("missing"))
    await other.shutdown()


class FakePlaylistExecutor:
    def context(self, entry):
        from syncope.application.dto.tasks import PlaylistTaskContext

        return PlaylistTaskContext(
            device_id=entry.device_id,
            device_name=entry.name,
            device_kind=entry.kind,
            roots=tuple((root.slot, root.raw) for root in entry.roots),
            excluded=tuple((root.slot, root.raw) for root in entry.excluded),
            extensions=("m3u8",),
            max_file_bytes=1024,
            max_entries=10,
            fingerprint=entry.fingerprint,
        )

    async def execute(self, entry, device, *, task_id, on_progress, is_stopping):
        from syncope.application.dto.playlists import PlaylistScanOutcome

        progress = PlaylistTaskProgress(scanned=1, candidates=1, processed=1, created=1)
        on_progress(progress)
        return PlaylistScanOutcome(
            scanned=1,
            candidates=1,
            processed=1,
            created=1,
            updated=0,
            skipped=0,
            entries_resolved=1,
            entries_skipped=0,
            enumeration_complete=True,
        )


async def test_playlist_scan_uses_the_playlist_executor_and_its_summary() -> None:
    journal = FakeJournal()
    entry = make_entry()
    registry = FakeRegistry(entry)
    provider = FakeProvider()
    provider.devices[entry.device_id.value] = FakeDevice()
    manager = make_manager(journal, registry, provider, playlists=FakePlaylistExecutor())
    record = await manager.submit_playlist_scan(DeviceId("pc"))
    assert record.kind is TaskKind.PLAYLIST_SCAN
    outcome = await manager.await_result(record.task_id)
    assert outcome.record.state is TaskState.SUCCEEDED
    assert outcome.record.kind is TaskKind.PLAYLIST_SCAN
    summary = outcome.record.summary
    assert summary is not None and summary.created == 1 and summary.complete is True
    assert isinstance(outcome.record.progress, PlaylistTaskProgress)
    assert outcome.record.progress.created == 1
    assert [event.event_type for event in journal.events] == [
        TaskEventType.CREATED,
        TaskEventType.STARTED,
        TaskEventType.SUCCEEDED,
    ]
    await manager.shutdown()
