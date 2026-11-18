"""Reusable fake journal, registry and transports (no SQL, no I/O)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from syncope.application.devices.ports import DeviceRegistryProtocol, DeviceTransportProviderProtocol
from syncope.application.dto.devices import DeviceEntry, ScanOptions
from syncope.application.dto.tasks import (
    TaskCursor,
    TaskEvent,
    TaskEventDraft,
    TaskId,
    TaskKind,
    TaskPage,
    TaskProgress,
    TaskRecord,
    TaskState,
)
from syncope.application.errors import TaskNotFoundError, TaskVersionConflictError
from syncope.application.tasks.manager import TaskManager
from syncope.application.tasks.ports import TaskJournalProtocol
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot
from syncope.domain.devices.scan import ScanProgress, ScanResult
from syncope.domain.paths.models import DeviceLocation


def make_entry(
    device_id: str = "pc",
    *,
    kind: DeviceKind = DeviceKind.WINDOWS,
    enabled: bool = True,
    roots: tuple[DeviceRoot, ...] | None = None,
    config_error: str | None = None,
) -> DeviceEntry:
    """A registry entry with a valid domain descriptor by default."""
    resolved_roots = roots or (
        (DeviceRoot(raw="/storage/emulated/0/Music", slot="music"),)
        if kind is DeviceKind.ANDROID
        else (DeviceRoot(raw=r"C:\Music", slot="music"),)
    )
    device = Device(
        device_id=DeviceId(device_id),
        kind=kind,
        roots=resolved_roots,
        target_root=resolved_roots[0],
        name=device_id,
    )
    return DeviceEntry(
        device_id=DeviceId(device_id),
        name=device_id,
        kind=kind,
        enabled=enabled,
        roots=resolved_roots,
        target_root=resolved_roots[0],
        excluded=(),
        options=ScanOptions(workers=2, progress_interval=0.1),
        fingerprint="fp-" + device_id,
        device=device,
        config_error=config_error,
    )


class FakeRegistry(DeviceRegistryProtocol):
    def __init__(self, *entries: DeviceEntry) -> None:
        self.entries = {entry.device_id.value: entry for entry in entries}

    def list(self) -> tuple[DeviceEntry, ...]:
        return tuple(self.entries.values())

    def get(self, device_id: DeviceId) -> DeviceEntry:
        from syncope.application.errors import UnknownDeviceError

        entry = self.entries.get(device_id.value)
        if entry is None:
            raise UnknownDeviceError(device_id.value)
        return entry


class FakeLease:
    def __init__(self, device: Any, on_close: Callable[[], None] | None = None) -> None:
        self.device = device
        self.closed = False
        self._on_close = on_close

    async def aclose(self) -> None:
        self.closed = True
        if self._on_close is not None:
            self._on_close()


class FakeProvider(DeviceTransportProviderProtocol):
    def __init__(self) -> None:
        self.devices: dict[str, Any] = {}
        self.leases: list[FakeLease] = []
        self.acquire_error: Exception | None = None
        self.reason: str | None = None
        self.calls = 0

    def unavailable_reason(self, entry: DeviceEntry) -> str | None:
        return self.reason

    async def acquire(self, entry: DeviceEntry) -> FakeLease:
        self.calls += 1
        if self.acquire_error is not None:
            raise self.acquire_error
        lease = FakeLease(self.devices[entry.device_id.value])
        self.leases.append(lease)
        return lease


@dataclass
class FakeDevice:
    """Programmable scan transport."""

    result: ScanResult = field(default_factory=lambda: ScanResult(entries=()))
    error: Exception | None = None
    gate: asyncio.Event | None = None
    progress: tuple[ScanProgress, ...] = ()
    calls: int = 0
    cancelled: bool = False

    async def full_scan(self, *, on_progress=None) -> ScanResult:
        self.calls += 1
        for item in self.progress:
            if on_progress is not None:
                await on_progress(item)
        if self.gate is not None:
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        if self.error is not None:
            raise self.error
        return self.result


class FakeJournal(TaskJournalProtocol):
    """Committed in-memory state; `ScopedFakeJournal` stages writes until commit."""

    def __init__(self) -> None:
        self.records: dict[str, TaskRecord] = {}
        self.events: list[TaskEvent] = []
        self.commits = 0
        self.fail_commits: set[int] = set()
        self.progress_writes = 0
        self.active = 0
        self.max_active = 0

    def fail_on_commit(self, number: int) -> None:
        self.fail_commits.add(number)

    def _append(self, task_id: TaskId, event: TaskEventDraft) -> None:
        sequence = 1 + max((e.sequence for e in self.events if e.task_id == task_id), default=0)
        self.events.append(
            TaskEvent(
                task_id=task_id,
                sequence=sequence,
                timestamp=event.timestamp,
                event_type=event.event_type,
                payload=event.payload,
            )
        )

    async def create(self, record: TaskRecord, event: TaskEventDraft) -> None:
        self.records[record.task_id.value] = record
        self._append(record.task_id, event)

    async def get(self, task_id: TaskId) -> TaskRecord:
        record = self.records.get(task_id.value)
        if record is None:
            raise TaskNotFoundError(task_id.value)
        return record

    async def list_page(
        self,
        *,
        state: TaskState | None,
        limit: int,
        cursor: TaskCursor | None,
        device_id: DeviceId | None = None,
    ) -> TaskPage:
        items = sorted(self.records.values(), key=lambda r: (r.created_at, r.task_id.value), reverse=True)
        if state is not None:
            items = [r for r in items if r.state is state]
        if device_id is not None:
            items = [r for r in items if r.device_id == device_id]
        if cursor is not None:
            items = [r for r in items if (r.created_at, r.task_id.value) < (cursor.created_at, cursor.task_id.value)]
        page = items[:limit]
        next_cursor = TaskCursor(page[-1].created_at, page[-1].task_id) if len(items) > limit and page else None
        return TaskPage(items=tuple(page), next_cursor=next_cursor)

    async def transition(
        self,
        record: TaskRecord,
        *,
        expected_state: TaskState,
        expected_version: int,
        event: TaskEventDraft,
    ) -> None:
        current = await self.get(record.task_id)
        if current.state is not expected_state or current.version != expected_version:
            raise TaskVersionConflictError(f"{current.state} v{current.version}")
        self.records[record.task_id.value] = record
        self._append(record.task_id, event)

    async def write_progress(self, task_id: TaskId, progress: TaskProgress, now: datetime) -> bool:
        self.progress_writes += 1
        record = await self.get(task_id)
        if record.state is not TaskState.RUNNING:
            return False
        from dataclasses import replace

        self.records[task_id.value] = replace(record, progress=progress, updated_at=now)
        return True

    async def append_event(self, task_id: TaskId, event: TaskEventDraft) -> bool:
        record = await self.get(task_id)
        if record.state.terminal:
            return False
        self._append(task_id, event)
        return True

    async def list_unfinished(self) -> tuple[TaskRecord, ...]:
        return tuple(r for r in self.records.values() if not r.state.terminal)

    async def list_events(self, task_id: TaskId, *, limit: int, after_sequence: int = 0) -> tuple[TaskEvent, ...]:
        return tuple(event for event in self.events if event.task_id == task_id and event.sequence > after_sequence)[
            :limit
        ]

    async def latest_for_device(
        self, device_id: DeviceId, *, kind: TaskKind | None = TaskKind.DEVICE_SCAN
    ) -> TaskRecord | None:
        candidates = [
            record
            for record in self.records.values()
            if record.device_id == device_id and (kind is None or record.kind is kind)
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda record: (record.created_at, record.task_id.value))

    async def latest(self, kind: TaskKind) -> TaskRecord | None:
        candidates = [record for record in self.records.values() if record.kind is kind]
        if not candidates:
            return None
        return max(candidates, key=lambda record: (record.created_at, record.task_id.value))


class ScopedFakeJournal:
    """Stages every write; reads see committed state only."""

    def __init__(self, journal: FakeJournal, staged: list[Callable[[], None]]) -> None:
        self._journal = journal
        self._staged = staged

    async def create(self, record: TaskRecord, event: TaskEventDraft) -> None:
        self._staged.append(lambda: self._journal.create(record, event))

    async def get(self, task_id: TaskId) -> TaskRecord:
        return await self._journal.get(task_id)

    async def list_page(self, **kwargs: Any) -> TaskPage:
        return await self._journal.list_page(**kwargs)

    async def transition(
        self,
        record: TaskRecord,
        *,
        expected_state: TaskState,
        expected_version: int,
        event: TaskEventDraft,
    ) -> None:
        current = await self._journal.get(record.task_id)
        if current.state is not expected_state or current.version != expected_version:
            raise TaskVersionConflictError(f"{current.state} v{current.version}")
        self._staged.append(
            lambda: self._journal.transition(
                record, expected_state=expected_state, expected_version=expected_version, event=event
            )
        )

    async def write_progress(self, task_id: TaskId, progress: TaskProgress, now: datetime) -> bool:
        self._staged.append(lambda: self._journal.write_progress(task_id, progress, now))
        return True

    async def append_event(self, task_id: TaskId, event: TaskEventDraft) -> bool:
        self._staged.append(lambda: self._journal.append_event(task_id, event))
        return True

    async def list_unfinished(self) -> tuple[TaskRecord, ...]:
        return await self._journal.list_unfinished()

    async def list_events(self, task_id: TaskId, *, limit: int, after_sequence: int = 0) -> tuple[TaskEvent, ...]:
        return await self._journal.list_events(task_id, limit=limit, after_sequence=after_sequence)

    async def latest_for_device(
        self,
        device_id: DeviceId,
        *,
        kind: TaskKind | None = TaskKind.DEVICE_SCAN,
    ) -> TaskRecord | None:
        return await self._journal.latest_for_device(device_id, kind=kind)

    async def latest(self, kind: TaskKind) -> TaskRecord | None:
        return await self._journal.latest(kind)


class FakeUoW:
    """Staged writes are applied only by a successful commit."""

    def __init__(self, journal: FakeJournal) -> None:
        self._journal = journal
        self._staged: list[Callable[[], None]] = []
        self.tasks = ScopedFakeJournal(journal, self._staged)

    async def __aenter__(self) -> FakeUoW:
        self._journal.active += 1
        self._journal.max_active = max(self._journal.max_active, self._journal.active)
        return self

    async def __aexit__(self, *args: object) -> None:
        self._staged.clear()
        self._journal.active -= 1

    async def commit(self) -> None:
        self._journal.commits += 1
        if self._journal.commits in self._journal.fail_commits:
            self._staged.clear()
            raise RuntimeError(f"commit {self._journal.commits} failed")
        staged = list(self._staged)
        self._staged.clear()
        for operation in staged:
            await operation()

    async def rollback(self) -> None:
        self._staged.clear()


class FakeUoWFactory:
    def __init__(self, journal: FakeJournal) -> None:
        self.journal = journal

    def __call__(self) -> FakeUoW:
        return FakeUoW(self.journal)


def make_manager(
    journal: FakeJournal,
    registry: FakeRegistry,
    provider: FakeProvider,
    **kwargs: Any,
) -> TaskManager:
    kwargs.setdefault("progress_interval", 0.05)
    kwargs.setdefault("cleanup_timeout", 5.0)
    return TaskManager(FakeUoWFactory(journal), registry, provider, **kwargs)


def locations(device_id: str, count: int) -> tuple[DeviceLocation, ...]:
    return tuple(
        DeviceLocation(device_id=DeviceId(device_id), raw_path=rf"C:\Music\file-{index}.mp3") for index in range(count)
    )


def make_record(
    entry: DeviceEntry,
    task_id: str,
    state: TaskState = TaskState.PENDING,
    *,
    created_at: datetime | None = None,
) -> TaskRecord:
    """A stored record used to seed journal history."""
    from syncope.application.dto.tasks import TaskContext, TaskKind

    now = created_at or datetime.now(UTC)
    return TaskRecord(
        task_id=TaskId(task_id),
        kind=TaskKind.DEVICE_SCAN,
        device_id=entry.device_id,
        state=state,
        version=1,
        created_at=now,
        updated_at=now,
        context=TaskContext(
            device_id=entry.device_id,
            device_name=entry.name,
            device_kind=entry.kind,
            roots=tuple((root.slot, root.raw) for root in entry.roots),
            excluded=(),
            options=entry.options,
            fingerprint=entry.fingerprint,
        ),
    )
