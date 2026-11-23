"""Matching task DTO invariants and versioned payload round-trips."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from factories.application import make_entry, make_record
from syncope.application.dto.serialization import (
    context_from_dict,
    context_to_dict,
    progress_from_dict,
    progress_to_dict,
    summary_from_dict,
    summary_to_dict,
)
from syncope.application.dto.tasks import (
    MAX_DIAGNOSTICS,
    MatchingTaskContext,
    MatchingTaskProgress,
    MatchingTaskSummary,
    TaskDiagnostic,
    TaskId,
    TaskKind,
    TaskRecord,
    TaskState,
)
from syncope.application.errors import InvalidTaskDataError
from syncope.domain.devices.models import DeviceId, DeviceKind


def context() -> MatchingTaskContext:
    return MatchingTaskContext(
        local_device_id=DeviceId("pc"),
        remote_device_id=DeviceId("phone"),
        local_kind=DeviceKind.WINDOWS,
        remote_kind=DeviceKind.ANDROID,
        pair_id="pair",
        pair_slot="music",
        scope_fingerprint="scope-fp",
        policy_fingerprint="policy-fp",
        accept_score=0.9,
        active_rule_count=2,
        algorithm_version=1,
        scope="pair",
    )


def progress() -> MatchingTaskProgress:
    return MatchingTaskProgress(
        local_loaded=4,
        remote_loaded=5,
        rule_checks=20,
        candidate_pairs=3,
        accepted=2,
        rejected=1,
        unmatched_local=1,
        unmatched_remote=2,
    )


def summary() -> MatchingTaskSummary:
    return MatchingTaskSummary(
        local_loaded=4,
        remote_loaded=5,
        rule_checks=20,
        candidate_pairs=3,
        accepted=2,
        rejected=1,
        unmatched_local=1,
        unmatched_remote=2,
        complete=True,
        duration_seconds=0.5,
    )


def test_matching_payloads_round_trip() -> None:
    assert context_from_dict(context_to_dict(context()), kind=TaskKind.MATCHING) == context()
    assert progress_from_dict(progress_to_dict(progress()), kind=TaskKind.MATCHING) == progress()
    assert summary_from_dict(summary_to_dict(summary()), kind=TaskKind.MATCHING) == summary()


def test_matching_payload_versions_and_kinds_are_not_mixed() -> None:
    with pytest.raises(InvalidTaskDataError):
        context_from_dict({**context_to_dict(context()), "v": 999}, kind=TaskKind.MATCHING)
    with pytest.raises(InvalidTaskDataError):
        progress_from_dict({**progress_to_dict(progress()), "v": 999}, kind=TaskKind.MATCHING)
    with pytest.raises(InvalidTaskDataError):
        summary_from_dict({**summary_to_dict(summary()), "v": 999}, kind=TaskKind.MATCHING)
    with pytest.raises(InvalidTaskDataError):
        progress_from_dict(progress_to_dict(progress()), kind=TaskKind.DEVICE_SCAN)


def test_matching_progress_merge_never_decreases_a_counter() -> None:
    first = MatchingTaskProgress(
        local_loaded=2,
        remote_loaded=3,
        rule_checks=10,
        candidate_pairs=1,
        accepted=1,
    )
    second = MatchingTaskProgress(
        local_loaded=4,
        remote_loaded=3,
        rule_checks=12,
        candidate_pairs=2,
        accepted=2,
    )

    merged = first.merged(second)

    assert merged.local_loaded == 4
    assert merged.remote_loaded == 3
    assert merged.rule_checks == 12
    assert merged.candidate_pairs == 2
    assert merged.accepted == 2


def test_matching_summary_requires_accepted_plus_rejected_to_match_candidates() -> None:
    with pytest.raises(InvalidTaskDataError):
        MatchingTaskSummary(
            local_loaded=1,
            remote_loaded=1,
            rule_checks=1,
            candidate_pairs=2,
            accepted=1,
            rejected=0,
            unmatched_local=0,
            unmatched_remote=0,
            complete=True,
            duration_seconds=0.0,
        )


def test_matching_progress_rejects_negative_and_impossible_counters() -> None:
    with pytest.raises(InvalidTaskDataError):
        MatchingTaskProgress(rule_checks=-1)
    with pytest.raises(InvalidTaskDataError):
        MatchingTaskProgress(candidate_pairs=1, accepted=1, rejected=1)
    with pytest.raises(InvalidTaskDataError):
        MatchingTaskProgress(local_loaded=1, unmatched_local=2)


def test_matching_summary_diagnostics_are_bounded() -> None:
    with pytest.raises(InvalidTaskDataError):
        MatchingTaskSummary(
            local_loaded=0,
            remote_loaded=0,
            rule_checks=0,
            candidate_pairs=0,
            accepted=0,
            rejected=0,
            unmatched_local=0,
            unmatched_remote=0,
            complete=True,
            duration_seconds=0.0,
            diagnostics=tuple(TaskDiagnostic(path="p", kind="issue", message="m") for _ in range(MAX_DIAGNOSTICS + 1)),
        )


def test_matching_task_record_requires_matching_payloads() -> None:
    now = datetime.now(UTC)
    record = TaskRecord(
        task_id=TaskId("matching-task"),
        kind=TaskKind.MATCHING,
        device_id=DeviceId("pc"),
        state=TaskState.PENDING,
        version=1,
        created_at=now,
        updated_at=now,
        context=context(),
        payload_version=1,
    )
    assert record.complete is None

    with pytest.raises(InvalidTaskDataError):
        TaskRecord(
            task_id=TaskId("matching-task"),
            kind=TaskKind.MATCHING,
            device_id=DeviceId("pc"),
            state=TaskState.PENDING,
            version=1,
            created_at=now,
            updated_at=now,
            context=make_record(make_entry(), "device-task").context,
            progress=MatchingTaskProgress(),
            payload_version=1,
        )
