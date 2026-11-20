"""Catalog service scenarios on a migrated SQLite database and fake readers."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest

from factories.application import make_entry
from syncope.application.catalog.errors import (
    CatalogPartialReadLimitError,
    CatalogPartialReadUnsupportedError,
)
from syncope.application.catalog.service import CatalogService
from syncope.application.dto.catalog import (
    AndroidCatalogPolicy,
    CatalogHashingPolicy,
    CatalogPolicy,
)
from syncope.application.dto.tasks import (
    CATALOG_PAYLOAD_VERSION,
    CatalogTaskProgress,
    TaskEventDraft,
    TaskEventType,
    TaskId,
    TaskKind,
    TaskRecord,
    TaskState,
)
from syncope.application.errors import InvalidRequestError, UnknownTrackError
from syncope.db.database import Database
from syncope.domain.catalog.models import (
    AndroidMetadataMode,
    AudioMetadata,
    CatalogDiagnostic,
    CatalogDiagnosticKind,
    HashOutcome,
    MetadataResult,
    MetadataStatus,
    TagMode,
)
from syncope.domain.devices.models import DeviceId, DeviceKind
from syncope.domain.devices.scan import ScanIssue, ScanIssueKind
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.snapshots.models import DeviceSnapshot, SnapshotResult, SnapshotScopeKind, TrackSnapshot
from syncope.domain.tracks.filters import TrackQuery
from syncope.domain.tracks.models import FileHash, TrackDuration, TrackFormat, TrackId, TrackTags

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


def policy(batch_size: int = 100) -> CatalogPolicy:
    return CatalogPolicy(
        audio_extensions=frozenset({"mp3", "flac", "wav"}),
        hashing=CatalogHashingPolicy(
            fast_hash_bytes=10,
            full_hash_enabled=False,
            concurrent_workers=2,
            read_chunk_bytes=1024,
            max_cache_bytes=1_000_000,
            max_file_bytes=1_000_000,
        ),
        batch_size=batch_size,
    )


def metadata(title: str = "Title", *, duration: int = 10, fmt: TrackFormat = TrackFormat.MP3) -> MetadataResult:
    return MetadataResult(
        status=MetadataStatus.PARSED,
        metadata=AudioMetadata(
            tags=TrackTags(artist="Artist", title=title, format=fmt),
            duration=TrackDuration(duration),
        ),
    )


def hashes(digest: str = "a" * 64, size: int = 100) -> HashOutcome:
    return HashOutcome(fast=FileHash(digest=digest, hashed_bytes=size, prefix_bytes=None))


class FakeSession:
    def __init__(self, result: MetadataResult, hash_outcome: HashOutcome, gate: asyncio.Event | None) -> None:
        self._result = result
        self._hashes = hash_outcome
        self._gate = gate

    async def metadata(self) -> MetadataResult:
        if self._gate is not None:
            await self._gate.wait()
        return self._result

    async def hashes(self, *, fast_hash_bytes: int | None, full_hash_enabled: bool) -> HashOutcome:
        return self._hashes


class FakeReader:
    def __init__(
        self,
        results: dict[str, tuple[MetadataResult, HashOutcome]],
        gates: dict[str, asyncio.Event] | None = None,
    ) -> None:
        self._results = results
        self._gates = gates or {}
        self.closed = False
        self.opened: list[str] = []

    @asynccontextmanager
    async def open_session(self, observation, *, max_file_bytes: int) -> AsyncIterator[FakeSession]:
        raw = observation.location.raw_path
        self.opened.append(raw)
        result, hash_outcome = self._results[raw]
        yield FakeSession(result, hash_outcome, self._gates.get(raw))

    async def aclose(self) -> None:
        self.closed = True


class FailingReader:
    """One opened session whose metadata raises an expected per-file error."""

    def __init__(self, error: Exception) -> None:
        self._error = error
        self.closed = False

    @asynccontextmanager
    async def open_session(self, observation, *, max_file_bytes: int) -> AsyncIterator[FakeSession]:
        del max_file_bytes
        yield FailingSession(self._error)

    async def aclose(self) -> None:
        self.closed = True


class FailingSession:
    def __init__(self, error: Exception) -> None:
        self._error = error

    async def metadata(self) -> MetadataResult:
        raise self._error

    async def hashes(self, *, fast_hash_bytes: int | None, full_hash_enabled: bool) -> HashOutcome:
        raise AssertionError("hashes must not run after a metadata failure")


class FakeDevice:
    def __init__(
        self,
        kind: DeviceKind,
        entries: tuple[TrackSnapshot, ...],
        *,
        issues: tuple[ScanIssue, ...] = (),
    ) -> None:
        self.kind = kind
        self.entries = entries
        self.issues = issues
        self.calls = 0

    async def take_snapshot(self, path=None, *, on_progress=None) -> SnapshotResult:
        self.calls += 1
        root = r"C:\Music" if self.kind is DeviceKind.WINDOWS else "/storage/emulated/0/Music"
        snapshot = DeviceSnapshot(
            device_id=self.entries[0].location.device_id if self.entries else device_id_for(self.kind),
            taken_at=NOW,
            entries=self.entries,
            kind=self.kind,
            scope=(root,),
            scope_kind=SnapshotScopeKind.LIBRARY,
            excluded=(),
            complete=not self.issues,
        )
        return SnapshotResult(snapshot=snapshot, issues=self.issues)


def device_id_for(kind: DeviceKind):
    from syncope.domain.devices.models import DeviceId

    return DeviceId("pc" if kind is DeviceKind.WINDOWS else "phone")


def snapshot_entry(kind: DeviceKind, raw: str, *, size: int = 100) -> TrackSnapshot:
    device_id = device_id_for(kind)
    return TrackSnapshot(location=DeviceLocation(device_id=device_id, raw_path=raw), size=size, modified_at=NOW)


async def run_scan(
    database: Database,
    entries: tuple[TrackSnapshot, ...],
    results: dict[str, tuple[MetadataResult, HashOutcome]],
    *,
    kind: DeviceKind = DeviceKind.WINDOWS,
    batch_size: int = 100,
    issues: tuple[ScanIssue, ...] = (),
    gates: dict[str, asyncio.Event] | None = None,
    task_id: TaskId | None = None,
):
    entry = make_entry("pc" if kind is DeviceKind.WINDOWS else "phone", kind=kind)
    reader = FakeReader(results, gates)
    service = CatalogService(database.unit_of_work, lambda _entry, _device: reader, policy(batch_size))
    device = FakeDevice(kind, entries, issues=issues)
    actual_task = task_id or TaskId("task-1")
    if task_id is not None:
        await seed_task(database, service, entry, task_id)
    outcome = await service.execute(
        entry,
        device,  # type: ignore[arg-type]
        task_id=actual_task,
        on_progress=lambda _progress: None,
        is_stopping=lambda: False,
    )
    return outcome, reader, service


async def seed_task(database: Database, service: CatalogService, entry, task_id: TaskId) -> None:
    record = TaskRecord(
        task_id=task_id,
        kind=TaskKind.CATALOG_SCAN,
        device_id=entry.device_id,
        state=TaskState.PENDING,
        version=1,
        created_at=NOW,
        updated_at=NOW,
        context=service.context(entry),
        payload_version=CATALOG_PAYLOAD_VERSION,
    )
    async with database.unit_of_work() as uow:
        await uow.tasks.create(
            record,
            TaskEventDraft(event_type=TaskEventType.CREATED, timestamp=NOW, payload={}),
        )
        await uow.commit()
    async with database.unit_of_work() as uow:
        running = record.start(NOW)
        await uow.tasks.transition(
            running,
            expected_state=record.state,
            expected_version=record.version,
            event=TaskEventDraft(event_type=TaskEventType.STARTED, timestamp=NOW, payload={}),
        )
        await uow.commit()


async def all_tracks(database: Database):
    async with database.unit_of_work() as uow:
        return await uow.tracks.find(TrackQuery(include_deleted=True))


async def test_scan_creates_only_audio_tracks(database: Database) -> None:
    entries = (
        snapshot_entry(DeviceKind.WINDOWS, r"C:\Music\a.mp3"),
        snapshot_entry(DeviceKind.WINDOWS, r"C:\Music\notes.txt"),
        snapshot_entry(DeviceKind.WINDOWS, r"C:\Music\b.flac"),
    )
    results = {
        r"C:\Music\a.mp3": (metadata(), hashes()),
        r"C:\Music\b.flac": (metadata(fmt=TrackFormat.FLAC), hashes("b" * 64)),
    }
    outcome, reader, _ = await run_scan(database, entries, results)
    assert outcome.scanned == 3 and outcome.eligible == 2
    assert outcome.created == 2 and outcome.complete is True
    assert reader.closed is True
    tracks = await all_tracks(database)
    assert {track.filename for track in tracks.tracks} == {"a.mp3", "b.flac"}


async def test_rescan_same_path_keeps_track_id_and_updates_tags(database: Database) -> None:
    raw = r"C:\Music\song.mp3"
    entry = (snapshot_entry(DeviceKind.WINDOWS, raw),)
    await run_scan(database, entry, {raw: (metadata("Before"), hashes())})
    first = (await all_tracks(database)).tracks[0]

    outcome, _, _ = await run_scan(database, entry, {raw: (metadata("After"), hashes("c" * 64))})
    tracks = await all_tracks(database)
    assert outcome.created == 0 and outcome.updated == 1
    assert len(tracks.tracks) == 1
    assert tracks.tracks[0].track_id == first.track_id
    assert tracks.tracks[0].tags.title == "After"


async def test_same_content_on_another_path_is_a_distinct_track(database: Database) -> None:
    entries = (
        snapshot_entry(DeviceKind.WINDOWS, r"C:\Music\one.mp3"),
        snapshot_entry(DeviceKind.WINDOWS, r"C:\Music\two.mp3"),
    )
    results = {
        r"C:\Music\one.mp3": (metadata(), hashes()),
        r"C:\Music\two.mp3": (metadata(), hashes()),
    }
    outcome, _, _ = await run_scan(database, entries, results)
    tracks = await all_tracks(database)
    assert outcome.created == 2
    assert len({track.track_id for track in tracks.tracks}) == 2


async def test_windows_case_only_path_is_the_same_location(database: Database) -> None:
    await run_scan(
        database,
        (snapshot_entry(DeviceKind.WINDOWS, r"C:\Music\Song.mp3"),),
        {r"C:\Music\Song.mp3": (metadata("Before"), hashes())},
    )
    first = (await all_tracks(database)).tracks[0]
    outcome, _, _ = await run_scan(
        database,
        (snapshot_entry(DeviceKind.WINDOWS, r"c:\music\song.mp3"),),
        {r"c:\music\song.mp3": (metadata("After"), hashes())},
    )
    tracks = await all_tracks(database)
    assert outcome.updated == 1
    assert len(tracks.tracks) == 1 and tracks.tracks[0].track_id == first.track_id


async def test_android_paths_remain_case_sensitive(database: Database) -> None:
    root = "/storage/emulated/0/Music"
    entries = (
        snapshot_entry(DeviceKind.ANDROID, f"{root}/A.mp3"),
        snapshot_entry(DeviceKind.ANDROID, f"{root}/a.mp3"),
    )
    results = {
        f"{root}/A.mp3": (metadata(), hashes()),
        f"{root}/a.mp3": (metadata(), hashes()),
    }
    outcome, _, _ = await run_scan(database, entries, results, kind=DeviceKind.ANDROID)
    assert outcome.created == 2
    assert len((await all_tracks(database)).tracks) == 2


async def test_partial_scan_does_not_delete_existing_tracks(database: Database) -> None:
    raw = r"C:\Music\song.mp3"
    await run_scan(database, (snapshot_entry(DeviceKind.WINDOWS, raw),), {raw: (metadata(), hashes())})
    issue = ScanIssue(path=r"C:\Music\broken", kind=ScanIssueKind.ACCESS_DENIED, message="denied")
    outcome, _, _ = await run_scan(database, (), {}, issues=(issue,))
    assert outcome.complete is False and outcome.scanned == 0
    assert len((await all_tracks(database)).tracks) == 1


async def test_malformed_audio_does_not_erase_previous_metadata(database: Database) -> None:
    raw = r"C:\Music\song.mp3"
    await run_scan(database, (snapshot_entry(DeviceKind.WINDOWS, raw),), {raw: (metadata("Before"), hashes())})
    failure = MetadataResult(
        status=MetadataStatus.READ_ERROR,
        diagnostics=(CatalogDiagnostic(path=raw, kind=CatalogDiagnosticKind.METADATA_ERROR, message="broken"),),
    )
    outcome, _, _ = await run_scan(
        database, (snapshot_entry(DeviceKind.WINDOWS, raw),), {raw: (failure, HashOutcome())}
    )
    tracks = await all_tracks(database)
    assert outcome.metadata_errors == 1 and outcome.skipped == 1
    assert outcome.complete is False
    assert tracks.tracks[0].tags.title == "Before"


async def test_deleted_track_is_not_resurrected(database: Database) -> None:
    raw = r"C:\Music\song.mp3"
    await run_scan(database, (snapshot_entry(DeviceKind.WINDOWS, raw),), {raw: (metadata(), hashes())})
    track = (await all_tracks(database)).tracks[0]
    async with database.unit_of_work() as uow:
        await uow.tracks.remove_tracks([track.track_id])
        await uow.commit()

    outcome, _, _ = await run_scan(
        database, (snapshot_entry(DeviceKind.WINDOWS, raw),), {raw: (metadata("New"), hashes())}
    )
    tracks = await all_tracks(database)
    assert outcome.skipped == 1 and outcome.created == 0
    assert tracks.tracks[0].is_deleted is True
    assert any(item.kind is CatalogDiagnosticKind.DELETED_TRACK_OBSERVED for item in outcome.diagnostics)


async def test_legacy_multi_location_track_is_not_overwritten(database: Database) -> None:
    raw = r"C:\Music\song.mp3"
    from factories.tracks import make_track
    from syncope.domain.devices.models import DeviceId

    first = DeviceLocation(device_id=DeviceId("pc"), raw_path=raw)
    second = DeviceLocation(device_id=DeviceId("pc"), raw_path=r"C:\Music\copy.mp3")
    legacy = make_track(locations=frozenset({first, second}))
    async with database.unit_of_work() as uow:
        await uow.tracks.add_tracks([legacy])
        await uow.commit()

    outcome, _, _ = await run_scan(
        database, (snapshot_entry(DeviceKind.WINDOWS, raw),), {raw: (metadata("New"), hashes())}
    )
    tracks = await all_tracks(database)
    assert outcome.skipped == 1 and outcome.updated == 0
    assert tracks.tracks[0].tags.title == legacy.tags.title
    assert any(item.kind is CatalogDiagnosticKind.LEGACY_MULTI_LOCATION for item in outcome.diagnostics)


async def test_hash_error_keeps_track_without_digest(database: Database) -> None:
    raw = r"C:\Music\song.mp3"
    diagnostic = CatalogDiagnostic(path=raw, kind=CatalogDiagnosticKind.HASH_ERROR, message="failed")
    outcome, _, _ = await run_scan(
        database,
        (snapshot_entry(DeviceKind.WINDOWS, raw),),
        {raw: (metadata(), HashOutcome(diagnostics=(diagnostic,)))},
    )
    track = (await all_tracks(database)).tracks[0]
    assert outcome.created == 1 and outcome.hash_errors == 1
    assert outcome.complete is False
    assert track.observations[0].fast_hash is None and track.observations[0].full_hash is None


async def test_non_audio_scan_commits_enumeration_progress(database: Database) -> None:
    task_id = TaskId("catalog-empty")
    entry = make_entry("pc", kind=DeviceKind.WINDOWS)
    reader = FakeReader({})
    service = CatalogService(database.unit_of_work, lambda _entry, _device: reader, policy())
    device = FakeDevice(DeviceKind.WINDOWS, (snapshot_entry(DeviceKind.WINDOWS, r"C:\Music\notes.txt"),))
    await seed_task(database, service, entry, task_id)
    outcome = await service.execute(
        entry,
        device,  # type: ignore[arg-type]
        task_id=task_id,
        on_progress=lambda _progress: None,
        is_stopping=lambda: False,
    )
    assert outcome.scanned == 1 and outcome.eligible == 0 and outcome.complete is True
    async with database.unit_of_work() as uow:
        record = await uow.tasks.get(task_id)
    assert isinstance(record.progress, CatalogTaskProgress)
    assert record.progress.scanned == 1 and record.progress.eligible == 0


async def test_empty_tags_are_valid_and_not_a_metadata_error(database: Database) -> None:
    raw = r"C:\Music\untagged.mp3"
    untagged = MetadataResult(
        status=MetadataStatus.PARSED,
        metadata=AudioMetadata(tags=TrackTags(format=TrackFormat.MP3), duration=TrackDuration(3)),
    )
    outcome, _, _ = await run_scan(database, (snapshot_entry(DeviceKind.WINDOWS, raw),), {raw: (untagged, hashes())})
    track = (await all_tracks(database)).tracks[0]
    assert outcome.created == 1 and outcome.metadata_errors == 0 and outcome.complete is True
    assert track.tags.artist is None and track.duration.value == 3


async def test_invalid_numeric_tag_is_a_diagnostic_not_a_processing_failure(database: Database) -> None:
    raw = r"C:\Music\weird-track-number.mp3"
    malformed = MetadataResult(
        status=MetadataStatus.PARSED,
        metadata=AudioMetadata(
            tags=TrackTags(artist="Artist", title="Title", format=TrackFormat.MP3),
            duration=TrackDuration(10),
        ),
        diagnostics=(
            CatalogDiagnostic(
                path=raw,
                kind=CatalogDiagnosticKind.INVALID_TAG,
                message="invalid track number tag: eclypse_me",
            ),
        ),
    )
    outcome, _, _ = await run_scan(database, (snapshot_entry(DeviceKind.WINDOWS, raw),), {raw: (malformed, hashes())})
    track = (await all_tracks(database)).tracks[0]
    assert outcome.created == 1 and outcome.metadata_errors == 0 and outcome.complete is True
    assert track.tags.track_number is None
    assert any(item.kind is CatalogDiagnosticKind.INVALID_TAG for item in outcome.diagnostics)


async def test_diagnostics_are_bounded_and_batches_cover_all_files(database: Database) -> None:
    entries = tuple(snapshot_entry(DeviceKind.WINDOWS, rf"C:\Music\bad-{index}.mp3") for index in range(150))
    failure = MetadataResult(
        status=MetadataStatus.READ_ERROR,
        diagnostics=(
            CatalogDiagnostic(
                path=r"C:\Music\bad.mp3",
                kind=CatalogDiagnosticKind.METADATA_ERROR,
                message="broken",
            ),
        ),
    )
    results = {entry.location.raw_path: (failure, HashOutcome()) for entry in entries}
    outcome, _, _ = await run_scan(database, entries, results)
    assert outcome.scanned == 150 and outcome.eligible == 150
    assert outcome.metadata_errors == 150 and outcome.complete is False
    assert len(outcome.diagnostics) == 100 and outcome.dropped_diagnostics == 50


async def test_read_queries_paginate_filter_and_search(database: Database) -> None:
    root = r"C:\Music"
    names = ("Alpha.mp3", "Beta.mp3", "Gamma.mp3")
    entries = tuple(snapshot_entry(DeviceKind.WINDOWS, f"{root}\\{name}") for name in names)
    results = {
        f"{root}\\{name}": (metadata(name.split(".")[0]), hashes(str(index) * 64))
        for index, name in enumerate(names, start=1)
    }
    await run_scan(database, entries, results)
    service = CatalogService(database.unit_of_work, lambda _entry, _device: FakeReader({}), policy())

    first = await service.list_tracks(limit=2)
    assert len(first.items) == 2 and first.next_cursor is not None
    second = await service.list_tracks(limit=2, cursor=first.next_cursor)
    assert len(second.items) == 1 and second.next_cursor is None
    assert {item.filename for item in first.items + second.items} == set(names)

    searched = await service.search_tracks("bet")
    assert [item.filename for item in searched.items] == ["Beta.mp3"]
    filtered = await service.list_tracks(device_id=DeviceId("pc"))
    assert len(filtered.items) == 3
    with pytest.raises(InvalidRequestError):
        await service.list_tracks(limit=501)
    with pytest.raises(UnknownTrackError):
        await service.get_track(TrackId("missing"))


async def test_cancellation_keeps_committed_batch_and_progress(database: Database) -> None:
    first_raw = r"C:\Music\first.mp3"
    second_raw = r"C:\Music\second.mp3"
    gate = asyncio.Event()
    task_id = TaskId("catalog-cancel")
    entry = make_entry("pc", kind=DeviceKind.WINDOWS)
    service = CatalogService(database.unit_of_work, lambda _entry, _device: reader, policy(batch_size=1))
    reader = FakeReader(
        {
            first_raw: (metadata("First"), hashes()),
            second_raw: (metadata("Second"), hashes("b" * 64)),
        },
        {second_raw: gate},
    )
    device = FakeDevice(
        DeviceKind.WINDOWS,
        (snapshot_entry(DeviceKind.WINDOWS, first_raw), snapshot_entry(DeviceKind.WINDOWS, second_raw)),
    )
    await seed_task(database, service, entry, task_id)

    task = asyncio.create_task(
        service.execute(
            entry,
            device,  # type: ignore[arg-type]
            task_id=task_id,
            on_progress=lambda _progress: None,
            is_stopping=lambda: False,
        )
    )
    while len((await all_tracks(database)).tracks) < 1:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    tracks = await all_tracks(database)
    assert len(tracks.tracks) == 1 and tracks.tracks[0].filename == "first.mp3"
    assert reader.closed is True
    async with database.unit_of_work() as uow:
        record = await uow.tasks.get(task_id)
    assert isinstance(record.progress, CatalogTaskProgress)
    assert record.progress.created == 1 and record.progress.eligible == 2


async def test_strict_missing_tags_skips_track_and_marks_partial(database: Database) -> None:
    raw = r"C:\Music\untagged.mp3"
    failure = MetadataResult(
        status=MetadataStatus.MISSING_TAGS,
        diagnostics=(
            CatalogDiagnostic(
                path=raw,
                kind=CatalogDiagnosticKind.MISSING_TAGS,
                message="file has neither artist nor title tag",
            ),
        ),
    )
    outcome, _, _ = await run_scan(
        database, (snapshot_entry(DeviceKind.WINDOWS, raw),), {raw: (failure, HashOutcome())}
    )
    assert outcome.metadata_errors == 1 and outcome.skipped == 1
    assert outcome.complete is False
    assert (await all_tracks(database)).tracks == []
    assert any(item.kind is CatalogDiagnosticKind.MISSING_TAGS for item in outcome.diagnostics)


async def test_lenient_raw_tags_are_persisted(database: Database) -> None:
    raw = r"C:\Music\raw-tags.mp3"
    tags = TrackTags(
        artist="Artist",
        title="Title",
        format=TrackFormat.MP3,
        raw_tags=(("genre", ("Rock", "Pop")), ("comment", ("Hello",))),
    )
    result = MetadataResult(
        status=MetadataStatus.PARSED,
        metadata=AudioMetadata(tags=tags, duration=TrackDuration(10)),
    )
    outcome, _, _ = await run_scan(database, (snapshot_entry(DeviceKind.WINDOWS, raw),), {raw: (result, hashes())})
    assert outcome.created == 1 and outcome.complete is True
    track = (await all_tracks(database)).tracks[0]
    assert track.tags.raw_tags == tags.raw_tags


async def test_normal_rescan_clears_stale_raw_tags(database: Database) -> None:
    raw = r"C:\Music\raw-tags.mp3"
    lenient = MetadataResult(
        status=MetadataStatus.PARSED,
        metadata=AudioMetadata(
            tags=TrackTags(
                artist="Artist",
                title="Title",
                format=TrackFormat.MP3,
                raw_tags=(("genre", ("Rock",)),),
            ),
            duration=TrackDuration(10),
        ),
    )
    await run_scan(database, (snapshot_entry(DeviceKind.WINDOWS, raw),), {raw: (lenient, hashes())})

    outcome, _, _ = await run_scan(
        database,
        (snapshot_entry(DeviceKind.WINDOWS, raw),),
        {raw: (metadata("Title"), hashes("b" * 64))},
    )
    track = (await all_tracks(database)).tracks[0]
    assert outcome.updated == 1
    assert track.tags.raw_tags == ()


async def test_partial_read_limit_is_a_per_file_diagnostic(database: Database) -> None:
    raw = r"C:\Music\budget.mp3"
    reader = FailingReader(CatalogPartialReadLimitError("metadata budget exhausted"))
    service = CatalogService(database.unit_of_work, lambda _entry, _device: reader, policy())
    device = FakeDevice(DeviceKind.WINDOWS, (snapshot_entry(DeviceKind.WINDOWS, raw),))
    outcome = await service.execute(
        make_entry("pc", kind=DeviceKind.WINDOWS),
        device,  # type: ignore[arg-type]
        task_id=TaskId("partial-limit"),
        on_progress=lambda _progress: None,
        is_stopping=lambda: False,
    )
    assert outcome.skipped == 1 and outcome.processing_failures == 1
    assert any(item.kind is CatalogDiagnosticKind.PARTIAL_READ_LIMIT for item in outcome.diagnostics)
    assert (await all_tracks(database)).tracks == []


async def test_partial_read_unsupported_is_a_per_file_diagnostic(database: Database) -> None:
    raw = r"C:\Music\unsupported.mp3"
    reader = FailingReader(CatalogPartialReadUnsupportedError("device lacks dd"))
    service = CatalogService(database.unit_of_work, lambda _entry, _device: reader, policy())
    device = FakeDevice(DeviceKind.WINDOWS, (snapshot_entry(DeviceKind.WINDOWS, raw),))
    outcome = await service.execute(
        make_entry("pc", kind=DeviceKind.WINDOWS),
        device,  # type: ignore[arg-type]
        task_id=TaskId("partial-unsupported"),
        on_progress=lambda _progress: None,
        is_stopping=lambda: False,
    )
    assert outcome.skipped == 1 and outcome.processing_failures == 1
    assert any(item.kind is CatalogDiagnosticKind.PARTIAL_READ_UNSUPPORTED for item in outcome.diagnostics)
    assert (await all_tracks(database)).tracks == []


def test_context_carries_catalog_tag_and_android_policy(database: Database) -> None:
    service = CatalogService(database.unit_of_work, lambda _entry, _device: FakeReader({}), policy())
    context = service.context(make_entry("pc", kind=DeviceKind.WINDOWS))
    assert context.tag_mode is TagMode.NORMAL
    assert context.android_metadata_mode is AndroidMetadataMode.FULL
    assert context.android_metadata_max_bytes == 8 * 1024 * 1024

    partial = CatalogPolicy(
        audio_extensions=frozenset({"mp3"}),
        hashing=policy().hashing,
        tag_mode=TagMode.LENIENT,
        android=AndroidCatalogPolicy(
            metadata_mode=AndroidMetadataMode.PARTIAL,
            metadata_max_bytes=1024 * 1024,
            metadata_chunk_bytes=64 * 1024,
        ),
    )
    service = CatalogService(database.unit_of_work, lambda _entry, _device: FakeReader({}), partial)
    context = service.context(make_entry("phone", kind=DeviceKind.ANDROID))
    assert context.tag_mode is TagMode.LENIENT
    assert context.android_metadata_mode is AndroidMetadataMode.PARTIAL
    assert context.android_metadata_max_bytes == 1024 * 1024
