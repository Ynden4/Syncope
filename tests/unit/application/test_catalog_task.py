"""Catalog task kind: v2 payloads, summary, progress and device-card isolation."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from factories.application import FakeDevice, FakeJournal, FakeProvider, FakeRegistry, make_entry, make_manager
from syncope.application.dto.catalog import CatalogScanOutcome
from syncope.application.dto.devices import ScanOptions
from syncope.application.dto.serialization import (
    context_from_dict,
    context_to_dict,
    progress_from_dict,
    progress_to_dict,
    record_to_dict,
    summary_from_dict,
    summary_to_dict,
)
from syncope.application.dto.tasks import (
    CATALOG_PAYLOAD_VERSION,
    PAYLOAD_VERSION,
    CatalogTaskContext,
    CatalogTaskProgress,
    CatalogTaskSummary,
    TaskContext,
    TaskId,
    TaskKind,
    TaskRecord,
    TaskState,
)
from syncope.application.errors import InvalidTaskDataError
from syncope.domain.catalog.models import (
    AndroidMetadataMode,
    CatalogDiagnostic,
    CatalogDiagnosticKind,
    TagMode,
)
from syncope.domain.devices.models import DeviceId, DeviceKind

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


class FakeCatalogExecutor:
    def __init__(self, result: CatalogScanOutcome) -> None:
        self._result = result
        self.contexts: list[CatalogTaskContext] = []

    def context(self, entry) -> CatalogTaskContext:
        context = CatalogTaskContext(
            device_id=entry.device_id,
            device_name=entry.name,
            device_kind=entry.kind,
            roots=tuple((root.slot, root.raw) for root in entry.roots),
            excluded=(),
            audio_extensions=("mp3", "flac"),
            fast_hash_bytes=1024,
            full_hash_enabled=False,
            batch_size=100,
            max_cache_bytes=1_000_000,
            max_file_bytes=500_000,
            fingerprint=entry.fingerprint,
        )
        self.contexts.append(context)
        return context

    async def execute(self, entry, device, *, task_id, on_progress, is_stopping):
        on_progress(CatalogTaskProgress(scanned=2, eligible=1, processed=1, created=1))
        return self._result


def setup(result: CatalogScanOutcome):
    journal = FakeJournal()
    entry = make_entry("pc")
    provider = FakeProvider()
    provider.devices[entry.device_id.value] = FakeDevice()
    manager = make_manager(
        journal,
        FakeRegistry(entry),
        provider,
        catalog=FakeCatalogExecutor(result),
    )
    return journal, manager


def outcome() -> CatalogScanOutcome:
    return CatalogScanOutcome(
        scanned=2,
        eligible=1,
        processed=1,
        created=1,
        updated=0,
        skipped=0,
        metadata_errors=0,
        hash_errors=0,
        processing_failures=0,
        enumeration_complete=True,
        diagnostics=(
            CatalogDiagnostic(
                path=r"C:\Music\a.mp3",
                kind=CatalogDiagnosticKind.SCAN_ISSUE,
                message="fine",
            ),
        ),
    )


def scan_context() -> TaskContext:
    return TaskContext(
        device_id=DeviceId("pc"),
        device_name="pc",
        device_kind=DeviceKind.WINDOWS,
        roots=(("music", r"C:\Music"),),
        excluded=(),
        options=ScanOptions(workers=1, progress_interval=0.5),
        fingerprint="f",
    )


async def test_catalog_scan_uses_v2_payloads_and_catalog_summary() -> None:
    journal, manager = setup(outcome())
    record = await manager.submit_catalog_scan(DeviceId("pc"))
    assert record.kind is TaskKind.CATALOG_SCAN
    assert record.payload_version == CATALOG_PAYLOAD_VERSION
    result = await manager.await_result(record.task_id)

    assert result.record.state is TaskState.SUCCEEDED
    assert isinstance(result.record.context, CatalogTaskContext)
    assert isinstance(result.record.summary, CatalogTaskSummary)
    assert result.record.summary.created == 1 and result.record.complete is True
    assert isinstance(result.record.progress, CatalogTaskProgress)
    assert result.record.progress.created == 1
    assert journal.events[-1].event_type.value == "succeeded"
    await manager.shutdown()


async def test_device_card_history_excludes_catalog_tasks() -> None:
    _, manager = setup(outcome())
    record = await manager.submit_catalog_scan(DeviceId("pc"))
    await manager.await_result(record.task_id)
    assert await manager.latest_scan(DeviceId("pc")) is None
    await manager.shutdown()


async def test_catalog_and_scan_payload_versions_are_kind_specific() -> None:
    assert TaskKind.DEVICE_SCAN.payload_version == PAYLOAD_VERSION
    assert TaskKind.CATALOG_SCAN.payload_version == CATALOG_PAYLOAD_VERSION
    with pytest.raises(InvalidTaskDataError):
        TaskRecord(
            task_id=TaskId("catalog"),
            kind=TaskKind.CATALOG_SCAN,
            device_id=DeviceId("pc"),
            state=TaskState.PENDING,
            version=1,
            created_at=NOW,
            updated_at=NOW,
            context=scan_context(),
            payload_version=PAYLOAD_VERSION,
        )


def test_catalog_payload_round_trip() -> None:
    context = CatalogTaskContext(
        device_id=DeviceId("pc"),
        device_name="pc",
        device_kind=DeviceKind.WINDOWS,
        roots=(("music", r"C:\Music"),),
        excluded=(),
        audio_extensions=("mp3",),
        fast_hash_bytes=None,
        full_hash_enabled=True,
        batch_size=100,
        max_cache_bytes=10,
        max_file_bytes=5,
        fingerprint="f",
        tag_mode=TagMode.LENIENT,
        android_metadata_mode=AndroidMetadataMode.PARTIAL,
        android_metadata_max_bytes=777,
    )
    assert context_from_dict(context_to_dict(context), kind=TaskKind.CATALOG_SCAN) == context
    progress = CatalogTaskProgress(scanned=3, created=1)
    assert progress_from_dict(progress_to_dict(progress), kind=TaskKind.CATALOG_SCAN) == progress
    summary = CatalogTaskSummary(
        scanned=3,
        eligible=1,
        processed=1,
        created=1,
        updated=0,
        skipped=0,
        metadata_errors=0,
        hash_errors=0,
        complete=True,
        duration_seconds=0.5,
    )
    assert summary_from_dict(summary_to_dict(summary), kind=TaskKind.CATALOG_SCAN) == summary
    record = TaskRecord(
        task_id=TaskId("catalog"),
        kind=TaskKind.CATALOG_SCAN,
        device_id=DeviceId("pc"),
        state=TaskState.SUCCEEDED,
        version=3,
        created_at=NOW,
        updated_at=NOW,
        context=context,
        progress=progress,
        summary=summary,
        payload_version=CATALOG_PAYLOAD_VERSION,
    )
    payload = record_to_dict(record)
    assert payload["context"]["v"] == 2
    assert payload["context"]["tag_mode"] == "lenient"
    assert payload["context"]["android_metadata_mode"] == "partial"
    assert payload["context"]["android_metadata_max_bytes"] == 777
    assert payload["summary"]["created"] == 1


def test_old_catalog_v2_context_decodes_with_defaults() -> None:
    context = CatalogTaskContext(
        device_id=DeviceId("pc"),
        device_name="pc",
        device_kind=DeviceKind.WINDOWS,
        roots=(("music", r"C:\Music"),),
        excluded=(),
        audio_extensions=("mp3",),
        fast_hash_bytes=1024,
        full_hash_enabled=False,
        batch_size=100,
        max_cache_bytes=10,
        max_file_bytes=5,
        fingerprint="f",
    )
    payload = context_to_dict(context)
    for key in ("tag_mode", "android_metadata_mode", "android_metadata_max_bytes"):
        payload.pop(key)
    restored = context_from_dict(payload, kind=TaskKind.CATALOG_SCAN)
    assert isinstance(restored, CatalogTaskContext)
    assert restored.tag_mode is TagMode.NORMAL
    assert restored.android_metadata_mode is AndroidMetadataMode.FULL
    assert restored.android_metadata_max_bytes == 8 * 1024 * 1024
