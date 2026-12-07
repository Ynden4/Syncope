"""Matching task lifecycle on fakes: no transport, terminal summary and cancellation."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from factories.application import (
    FakeJournal,
    FakeProvider,
    FakeRegistry,
    make_entry,
    make_manager,
)
from factories.matching import FakeMatchingReads, FakeMatchingUoWFactory, make_matching_track
from syncope.application.dto.tasks import (
    MatchingTaskProgress,
    MatchingTaskSummary,
    TaskEventType,
    TaskId,
    TaskKind,
    TaskState,
)
from syncope.application.errors import InvalidRequestError
from syncope.application.matching.ports import (
    MatchingLimits,
    MatchingOutcome,
    MatchingPreparation,
    MatchSide,
)
from syncope.application.matching.service import MatchingService
from syncope.application.settings.policies import MatchingSettings
from syncope.config.converters import to_matching_settings
from syncope.config.models import (
    AppConfig,
    DevicesConfig,
    MatchingConfig,
    TagsRuleConfig,
    WindowsDeviceConfig,
)
from syncope.domain.devices.models import DeviceId, DeviceKind


def config() -> MatchingConfig:
    return MatchingConfig(rules=(TagsRuleConfig(id="tags", kind="tags", priority=10, weight=1.0, fuzzy=False),))


def settings() -> MatchingSettings:
    return to_matching_settings(
        AppConfig(
            schema_version=1,
            devices=DevicesConfig(
                master="pc",
                items=(WindowsDeviceConfig(kind="windows", id="pc", name="pc"),),
            ),
            matching=config(),
        )
    )


def setup(*, limits: MatchingLimits | None = None) -> tuple[FakeJournal, FakeProvider, FakeMatchingReads, object]:
    journal = FakeJournal()
    local = make_entry("pc")
    remote = make_entry("phone", kind=DeviceKind.ANDROID)
    registry = FakeRegistry(local, remote)
    provider = FakeProvider()
    reads = FakeMatchingReads(
        {
            MatchSide.LOCAL: (make_matching_track("local"),),
            MatchSide.REMOTE: (make_matching_track("remote", side=MatchSide.REMOTE),),
        }
    )
    service = MatchingService(FakeMatchingUoWFactory(reads), settings(), limits=limits or MatchingLimits())
    manager = make_manager(journal, registry, provider, matching=service)
    return journal, provider, reads, manager


async def test_matching_succeeds_without_acquiring_a_transport() -> None:
    journal, provider, _, manager = setup()

    record = await manager.submit_matching(DeviceId("pc"), DeviceId("phone"))
    assert record.kind is TaskKind.MATCHING
    assert record.device_id == DeviceId("pc")
    assert record.state is TaskState.PENDING

    outcome = await manager.await_result(record.task_id)

    assert outcome.record.state is TaskState.SUCCEEDED
    assert isinstance(outcome.result, MatchingOutcome)
    assert provider.calls == 0 and provider.leases == []
    summary = outcome.record.summary
    assert isinstance(summary, MatchingTaskSummary)
    assert summary.candidate_pairs == 1 and summary.accepted == 1 and summary.complete is True
    assert isinstance(outcome.record.progress, MatchingTaskProgress)
    assert outcome.record.progress.candidate_pairs == 1
    assert [event.event_type for event in journal.events] == [
        TaskEventType.CREATED,
        TaskEventType.STARTED,
        TaskEventType.SUCCEEDED,
    ]
    terminal = journal.events[-1]
    assert "local_track_id" not in str(dict(terminal.payload))
    assert "remote_track_id" not in str(dict(terminal.payload))
    await manager.shutdown()


async def test_matching_failure_is_a_typed_failed_task() -> None:
    _, provider, reads, manager = setup()
    reads.error = RuntimeError("database vanished")

    record = await manager.submit_matching(DeviceId("pc"), DeviceId("phone"))
    outcome = await manager.await_result(record.task_id)

    assert outcome.record.state is TaskState.FAILED
    assert outcome.record.error is not None and outcome.record.error.code == "matching_failed"
    assert outcome.result is None
    assert provider.calls == 0
    await manager.shutdown()


async def test_matching_limit_exceeded_is_a_failed_task_without_a_truncated_report() -> None:
    _, _, reads, manager = setup(limits=MatchingLimits(max_tracks_per_side=1))
    reads.sides[MatchSide.LOCAL] = (
        make_matching_track("local-a"),
        make_matching_track("local-b"),
    )

    record = await manager.submit_matching(DeviceId("pc"), DeviceId("phone"))
    outcome = await manager.await_result(record.task_id)

    assert outcome.record.state is TaskState.FAILED
    assert outcome.record.error is not None and outcome.record.error.code == "matching_limit_exceeded"
    assert outcome.result is None
    await manager.shutdown()


class GatedMatchingExecutor:
    def __init__(self, preparation: MatchingPreparation) -> None:
        self.preparation = preparation
        self.started = asyncio.Event()
        self.gate = asyncio.Event()

    def prepare(self, local: object, remote: object, pair_id: str | None) -> MatchingPreparation:
        del local, remote, pair_id
        return self.preparation

    async def execute(
        self,
        preparation: MatchingPreparation,
        *,
        task_id: TaskId,
        on_progress: Callable[[MatchingTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> MatchingOutcome:
        del preparation, task_id, on_progress, is_stopping
        self.started.set()
        await self.gate.wait()
        raise AssertionError("the gate must be cancelled")


async def test_matching_cancellation_is_terminal_without_a_report() -> None:
    journal = FakeJournal()
    local = make_entry("pc")
    remote = make_entry("phone", kind=DeviceKind.ANDROID)
    registry = FakeRegistry(local, remote)
    provider = FakeProvider()
    preparation = MatchingService(
        FakeMatchingUoWFactory(FakeMatchingReads({})),
        settings(),
    ).prepare(local, remote, None)
    executor = GatedMatchingExecutor(preparation)
    manager = make_manager(journal, registry, provider, matching=executor)

    record = await manager.submit_matching(DeviceId("pc"), DeviceId("phone"))
    await asyncio.wait_for(executor.started.wait(), timeout=5)
    cancelled = await manager.request_cancellation(record.task_id)
    outcome = await manager.await_result(record.task_id)

    assert cancelled.state is TaskState.CANCELLED
    assert outcome.record.state is TaskState.CANCELLED and outcome.result is None
    assert provider.calls == 0
    types = [event.event_type for event in journal.events]
    assert TaskEventType.CANCEL_REQUESTED in types and types[-1] is TaskEventType.CANCELLED
    await manager.shutdown()


async def test_matching_prepare_rejects_same_device_before_creating_a_task() -> None:
    journal, provider, _, manager = setup()

    with pytest.raises(InvalidRequestError, match="different devices"):
        await manager.submit_matching(DeviceId("pc"), DeviceId("pc"))

    assert journal.records == {} and provider.calls == 0
    await manager.shutdown()
