"""Playlist ingestion scenarios on a migrated SQLite database and fake readers."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from factories.application import make_entry
from factories.paths import make_location
from factories.tracks import make_track
from syncope.application.dto.playlists import PlaylistScanPolicy
from syncope.application.dto.tasks import (
    PLAYLIST_PAYLOAD_VERSION,
    PlaylistTaskProgress,
    TaskEventDraft,
    TaskEventType,
    TaskId,
    TaskKind,
    TaskRecord,
    TaskState,
)
from syncope.application.playlists.errors import PlaylistTransportError
from syncope.application.playlists.service import PlaylistService
from syncope.db.database import Database
from syncope.domain.devices.models import DeviceId, DeviceKind
from syncope.domain.devices.scan import FilePrecondition, ScanIssue, ScanIssueKind
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.models import PlaylistDiagnosticKind
from syncope.domain.playlists.publish import claim_bytes
from syncope.domain.snapshots.models import DeviceSnapshot, SnapshotResult, SnapshotScopeKind, TrackSnapshot
from syncope.domain.tracks.models import TrackId

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
ROOT = r"C:\Music"
PLAYLIST = r"C:\Music\Lists\Mix.m3u8"


def policy(*extensions: str) -> PlaylistScanPolicy:
    return PlaylistScanPolicy(extensions=frozenset(extensions or ("m3u8", "m3u")))


def snapshot_entry(raw: str, data: bytes, *, size: int | None = None) -> TrackSnapshot:
    return TrackSnapshot(
        location=make_location("pc", raw),
        size=len(data) if size is None else size,
        modified_at=NOW,
    )


class FakeDevice:
    def __init__(self, entries: tuple[TrackSnapshot, ...], *, issues: tuple[ScanIssue, ...] = ()) -> None:
        self.entries = entries
        self.issues = issues
        self.calls = 0

    async def take_snapshot(self, path=None, *, on_progress=None) -> SnapshotResult:
        self.calls += 1
        snapshot = DeviceSnapshot(
            device_id=DeviceId("pc"),
            taken_at=NOW,
            entries=self.entries,
            kind=DeviceKind.WINDOWS,
            scope=(ROOT,),
            scope_kind=SnapshotScopeKind.LIBRARY,
            complete=not self.issues,
        )
        return SnapshotResult(snapshot=snapshot, issues=self.issues)


class FakeReader:
    def __init__(
        self,
        files: dict[str, bytes],
        *,
        errors: dict[str, Exception] | None = None,
    ) -> None:
        self._files = files
        self._errors = errors or {}
        self.calls: list[str] = []
        self.closed = False

    async def read(
        self,
        location: DeviceLocation,
        expected: FilePrecondition,
        *,
        max_bytes: int,
    ) -> bytes:
        self.calls.append(location.raw_path)
        error = self._errors.get(location.raw_path)
        if error is not None:
            raise error
        return self._files[location.raw_path]

    async def aclose(self) -> None:
        self.closed = True


async def add_tracks(database: Database, *tracks: object) -> None:
    async with database.unit_of_work() as uow:
        await uow.tracks.add_tracks(list(tracks))  # type: ignore[arg-type]
        await uow.commit()


async def seed_task(database: Database, service: PlaylistService, entry: object, task_id: TaskId) -> None:
    record = TaskRecord(
        task_id=task_id,
        kind=TaskKind.PLAYLIST_SCAN,
        device_id=DeviceId("pc"),
        state=TaskState.PENDING,
        version=1,
        created_at=NOW,
        updated_at=NOW,
        context=service.context(entry),  # type: ignore[arg-type]
        payload_version=PLAYLIST_PAYLOAD_VERSION,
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


async def run_scan(
    database: Database,
    files: dict[str, bytes],
    *,
    policy_extensions: tuple[str, ...] = ("m3u8", "m3u"),
    errors: dict[str, Exception] | None = None,
    entries: tuple[TrackSnapshot, ...] | None = None,
    issues: tuple[ScanIssue, ...] = (),
    stopping: list[bool] | None = None,
    task_id: TaskId | None = None,
) -> tuple[object, FakeReader, PlaylistService, TaskId]:
    entry = make_entry("pc", kind=DeviceKind.WINDOWS)
    reader = FakeReader(files, errors=errors)
    service = PlaylistService(database.unit_of_work, lambda _entry, _device: reader, policy(*policy_extensions))
    actual_task = task_id or TaskId("playlist-task")
    await seed_task(database, service, entry, actual_task)
    device = FakeDevice(
        entries if entries is not None else tuple(snapshot_entry(raw, data) for raw, data in files.items()),
        issues=issues,
    )
    outcome = await service.execute(
        entry,
        device,  # type: ignore[arg-type]
        task_id=actual_task,
        on_progress=lambda _progress: None,
        is_stopping=lambda: bool(stopping and stopping[0]),
    )
    return outcome, reader, service, actual_task


async def page(database: Database):
    async with database.unit_of_work() as uow:
        return await uow.playlist_reads.list_page(device_id=None, limit=50, cursor=None)


async def details(database: Database, playlist_id):
    async with database.unit_of_work() as uow:
        return await uow.playlist_reads.get_details(playlist_id)


async def progress(database: Database, task_id: TaskId) -> PlaylistTaskProgress:
    async with database.unit_of_work() as uow:
        record = await uow.tasks.get(task_id)
    assert isinstance(record.progress, PlaylistTaskProgress)
    return record.progress


def playlist(*lines: str) -> bytes:
    return ("\n".join(lines) + "\n").encode("utf-8")


async def test_import_creates_playlist_and_resolves_entries(database: Database) -> None:
    one = make_track(
        filename="one.flac",
        track_id=TrackId("one"),
        locations=frozenset({make_location("pc", r"C:\Music\Album\one.flac")}),
    )
    two = make_track(
        filename="two.flac",
        track_id=TrackId("two"),
        locations=frozenset({make_location("pc", r"C:\Music\Album\two.flac")}),
    )
    await add_tracks(database, one, two)
    data = playlist("../Album/one.flac", "../Album/two.flac", "../Album/one.flac")
    outcome, reader, _, task_id = await run_scan(database, {PLAYLIST: data})

    assert outcome.created == 1 and outcome.complete is True
    assert outcome.entries_resolved == 3 and outcome.entries_skipped == 0
    assert reader.calls == [PLAYLIST] and reader.closed is True
    found = await page(database)
    assert len(found.items) == 1
    header = found.items[0]
    assert header.name == "Mix" and header.filename == "Mix.m3u8"
    assert header.relative_path == "Lists/Mix.m3u8"
    assert header.track_count == 3
    shown = await details(database, header.playlist_id)
    assert shown is not None
    assert [(item.position, item.track_id.value) for item in shown.entries] == [
        (0, "one"),
        (1, "two"),
        (2, "one"),
    ]
    counters = await progress(database, task_id)
    assert counters.created == 1 and counters.entries_resolved == 3


async def test_reimport_keeps_playlist_id_and_replaces_entries(database: Database) -> None:
    one = make_track(track_id=TrackId("one"), locations=frozenset({make_location("pc", r"C:\Music\Album\one.flac")}))
    two = make_track(track_id=TrackId("two"), locations=frozenset({make_location("pc", r"C:\Music\Album\two.flac")}))
    await add_tracks(database, one, two)
    await run_scan(database, {PLAYLIST: playlist("../Album/one.flac", "../Album/two.flac")})
    first = (await page(database)).items[0]

    outcome, _, _, _ = await run_scan(
        database,
        {PLAYLIST: playlist("../Album/two.flac", "../Album/one.flac")},
        task_id=TaskId("second"),
    )
    assert outcome.created == 0 and outcome.updated == 1
    after = (await page(database)).items[0]
    assert after.playlist_id == first.playlist_id and after.track_count == 2
    shown = await details(database, first.playlist_id)
    assert [item.track_id.value for item in shown.entries] == ["two", "one"]


async def test_partial_resolution_replaces_old_entries_and_reports_line(database: Database) -> None:
    one = make_track(track_id=TrackId("one"), locations=frozenset({make_location("pc", r"C:\Music\Album\one.flac")}))
    two = make_track(track_id=TrackId("two"), locations=frozenset({make_location("pc", r"C:\Music\Album\two.flac")}))
    await add_tracks(database, one, two)
    await run_scan(database, {PLAYLIST: playlist("../Album/one.flac", "../Album/two.flac")})
    first = (await page(database)).items[0]

    outcome, _, _, _ = await run_scan(
        database,
        {PLAYLIST: playlist("../Album/two.flac", "../Album/missing.flac", "../Album/one.flac")},
        task_id=TaskId("partial"),
    )
    assert outcome.updated == 1 and outcome.entries_resolved == 2 and outcome.entries_skipped == 1
    shown = await details(database, first.playlist_id)
    assert [(item.position, item.track_id.value) for item in shown.entries] == [(0, "two"), (1, "one")]
    assert any(item.code is PlaylistDiagnosticKind.TRACK_NOT_FOUND and item.line == 2 for item in outcome.diagnostics)


async def test_all_entries_missing_does_not_touch_previous_copy(database: Database) -> None:
    one = make_track(track_id=TrackId("one"), locations=frozenset({make_location("pc", r"C:\Music\Album\one.flac")}))
    await add_tracks(database, one)
    await run_scan(database, {PLAYLIST: playlist("../Album/one.flac")})
    first = (await page(database)).items[0]

    outcome, _, _, _ = await run_scan(
        database,
        {PLAYLIST: playlist("../Album/missing.flac")},
        task_id=TaskId("missing"),
    )
    assert outcome.skipped == 1 and outcome.created == 0 and outcome.updated == 0
    assert any(item.code is PlaylistDiagnosticKind.NO_RESOLVED_ENTRIES for item in outcome.diagnostics)
    shown = await details(database, first.playlist_id)
    assert [item.track_id.value for item in shown.entries] == ["one"]


async def test_invalid_file_does_not_erase_previous_copy(database: Database) -> None:
    one = make_track(track_id=TrackId("one"), locations=frozenset({make_location("pc", r"C:\Music\Album\one.flac")}))
    await add_tracks(database, one)
    await run_scan(database, {PLAYLIST: playlist("../Album/one.flac")})
    first = (await page(database)).items[0]

    outcome, _, _, _ = await run_scan(
        database,
        {PLAYLIST: b"\xff\xfe not utf-8"},
        task_id=TaskId("invalid"),
    )
    assert outcome.skipped == 1
    assert any(item.code is PlaylistDiagnosticKind.INVALID_ENCODING for item in outcome.diagnostics)
    shown = await details(database, first.playlist_id)
    assert [item.track_id.value for item in shown.entries] == ["one"]


async def test_empty_file_clears_entries_of_previous_copy(database: Database) -> None:
    one = make_track(track_id=TrackId("one"), locations=frozenset({make_location("pc", r"C:\Music\Album\one.flac")}))
    await add_tracks(database, one)
    await run_scan(database, {PLAYLIST: playlist("../Album/one.flac")})
    first = (await page(database)).items[0]

    outcome, _, _, _ = await run_scan(database, {PLAYLIST: b""}, task_id=TaskId("empty"))
    assert outcome.updated == 1 and outcome.entries_resolved == 0
    after = (await page(database)).items[0]
    assert after.playlist_id == first.playlist_id and after.track_count == 0


async def test_enabled_unsupported_extension_is_diagnosed_without_read(database: Database) -> None:
    raw = r"C:\Music\Lists\Mix.m3u"
    outcome, reader, _, _ = await run_scan(database, {raw: b"x\n"})
    assert outcome.skipped == 1 and reader.calls == []
    assert any(item.code is PlaylistDiagnosticKind.UNSUPPORTED_FORMAT for item in outcome.diagnostics)


async def test_disabled_m3u8_is_not_imported(database: Database) -> None:
    outcome, reader, _, _ = await run_scan(database, {PLAYLIST: b"x\n"}, policy_extensions=("m3u",))
    assert outcome.candidates == 0 and reader.calls == [] and outcome.complete is True


async def test_deleted_track_and_unknown_path_are_skipped(database: Database) -> None:
    deleted = make_track(
        track_id=TrackId("deleted"),
        is_deleted=True,
        locations=frozenset({make_location("pc", r"C:\Music\Album\deleted.flac")}),
    )
    await add_tracks(database, deleted)
    outcome, _, _, _ = await run_scan(
        database,
        {PLAYLIST: playlist("../Album/deleted.flac", "../Album/unknown.flac")},
        task_id=TaskId("deleted"),
    )
    assert outcome.entries_skipped == 2
    assert {item.code for item in outcome.diagnostics} >= {
        PlaylistDiagnosticKind.TRACK_DELETED,
        PlaylistDiagnosticKind.TRACK_NOT_FOUND,
    }
    assert (await page(database)).items == ()


async def test_file_error_and_transport_error_are_distinct(database: Database) -> None:
    from syncope.application.playlists.errors import PlaylistSourceChangedError

    outcome, _, _, _ = await run_scan(
        database,
        {PLAYLIST: b"../Album/one.flac\n"},
        errors={PLAYLIST: PlaylistSourceChangedError("changed")},
        task_id=TaskId("changed"),
    )
    assert outcome.skipped == 1
    assert any(item.code is PlaylistDiagnosticKind.SOURCE_CHANGED for item in outcome.diagnostics)

    entry = make_entry("pc", kind=DeviceKind.WINDOWS)
    reader = FakeReader({PLAYLIST: b""}, errors={PLAYLIST: PlaylistTransportError("session lost")})
    service = PlaylistService(database.unit_of_work, lambda _entry, _device: reader, policy())
    await seed_task(database, service, entry, TaskId("transport"))
    device = FakeDevice((snapshot_entry(PLAYLIST, b""),))
    with pytest.raises(PlaylistTransportError):
        await service.execute(
            entry,
            device,  # type: ignore[arg-type]
            task_id=TaskId("transport"),
            on_progress=lambda _progress: None,
            is_stopping=lambda: False,
        )


async def test_snapshot_issue_makes_the_task_partial(database: Database) -> None:
    issue = ScanIssue(path=ROOT, kind=ScanIssueKind.ACCESS_DENIED, message="denied")
    outcome, _, _, _ = await run_scan(database, {}, issues=(issue,))
    assert outcome.enumeration_complete is False and outcome.complete is False
    assert any(item.code is PlaylistDiagnosticKind.SCAN_ISSUE for item in outcome.diagnostics)


async def test_conflicting_observations_are_skipped_once(database: Database) -> None:
    first = snapshot_entry(r"C:\Music\Lists\Mix.m3u8", b"a")
    second = TrackSnapshot(
        location=make_location("pc", r"c:\music\lists\mix.m3u8"),
        size=2,
        modified_at=NOW,
    )
    fake_snapshot = SimpleNamespace(
        entries=(first, second),
        complete=True,
    )
    fake_result = SimpleNamespace(snapshot=fake_snapshot, issues=())
    entry = make_entry("pc", kind=DeviceKind.WINDOWS)
    reader = FakeReader({})
    service = PlaylistService(database.unit_of_work, lambda _entry, _device: reader, policy())
    await seed_task(database, service, entry, TaskId("conflict"))

    class ConflictDevice:
        async def take_snapshot(self, path=None, *, on_progress=None):
            return fake_result

    outcome = await service.execute(
        entry,
        ConflictDevice(),  # type: ignore[arg-type]
        task_id=TaskId("conflict"),
        on_progress=lambda _progress: None,
        is_stopping=lambda: False,
    )
    assert outcome.scanned == 1 and outcome.candidates == 1 and outcome.skipped == 1
    assert any(item.code is PlaylistDiagnosticKind.CONFLICTING_OBSERVATION for item in outcome.diagnostics)
    assert reader.calls == []


async def test_stopping_after_first_file_keeps_only_committed_progress(database: Database) -> None:
    one = make_track(track_id=TrackId("one"), locations=frozenset({make_location("pc", r"C:\Music\Album\one.flac")}))
    two = make_track(track_id=TrackId("two"), locations=frozenset({make_location("pc", r"C:\Music\Album\two.flac")}))
    await add_tracks(database, one, two)
    first = r"C:\Music\Lists\A.m3u8"
    second = r"C:\Music\Lists\B.m3u8"
    files = {
        first: playlist("../Album/one.flac"),
        second: playlist("../Album/two.flac"),
    }
    stopping = [False]
    entry = make_entry("pc", kind=DeviceKind.WINDOWS)
    reader = FakeReader(files)
    service = PlaylistService(database.unit_of_work, lambda _entry, _device: reader, policy())
    task_id = TaskId("stopping")
    await seed_task(database, service, entry, task_id)
    device = FakeDevice(tuple(snapshot_entry(raw, data) for raw, data in files.items()))
    outcome = await service.execute(
        entry,
        device,  # type: ignore[arg-type]
        task_id=task_id,
        on_progress=lambda _progress: stopping.__setitem__(0, True),
        is_stopping=lambda: stopping[0],
    )
    assert outcome.processed == 1 and outcome.enumeration_complete is False
    assert reader.calls == [first]
    assert len((await page(database)).items) == 1
    counters = await progress(database, task_id)
    assert counters.processed == 1 and counters.candidates == 2


async def test_cancellation_after_first_commit_keeps_only_that_playlist(database: Database) -> None:
    import asyncio

    one = make_track(track_id=TrackId("one"), locations=frozenset({make_location("pc", r"C:\Music\Album\one.flac")}))
    await add_tracks(database, one)
    first = r"C:\Music\Lists\A.m3u8"
    second = r"C:\Music\Lists\B.m3u8"
    files = {first: playlist("../Album/one.flac"), second: playlist("../Album/one.flac")}

    class CancellingReader(FakeReader):
        async def read(self, location, expected, *, max_bytes):
            if location.raw_path == second:
                raise asyncio.CancelledError
            return await super().read(location, expected, max_bytes=max_bytes)

    entry = make_entry("pc", kind=DeviceKind.WINDOWS)
    reader = CancellingReader(files)
    service = PlaylistService(database.unit_of_work, lambda _entry, _device: reader, policy())
    task_id = TaskId("cancel")
    await seed_task(database, service, entry, task_id)
    device = FakeDevice(tuple(snapshot_entry(raw, data) for raw, data in files.items()))
    with pytest.raises(asyncio.CancelledError):
        await service.execute(
            entry,
            device,  # type: ignore[arg-type]
            task_id=task_id,
            on_progress=lambda _progress: None,
            is_stopping=lambda: False,
        )
    assert [item.filename for item in (await page(database)).items] == ["A.m3u8"]
    counters = await progress(database, task_id)
    assert counters.processed == 1 and counters.created == 1
    assert reader.closed is True


async def test_control_character_in_a_path_line_is_a_file_diagnostic(database: Database) -> None:
    outcome, reader, _, _ = await run_scan(database, {PLAYLIST: b"song\x01.mp3\n"}, task_id=TaskId("control"))
    assert outcome.skipped == 1 and reader.calls == [PLAYLIST]
    assert any(item.code is PlaylistDiagnosticKind.INVALID_PATH for item in outcome.diagnostics)


async def test_unfinished_create_claim_is_skipped_not_imported(database: Database) -> None:
    outcome, _, _, _ = await run_scan(
        database,
        {PLAYLIST: claim_bytes("0123456789abcdef0123456789abcdef")},
        task_id=TaskId("claim"),
    )
    assert outcome.skipped == 1 and outcome.created == 0
    assert any(
        item.code is PlaylistDiagnosticKind.SCAN_ISSUE and "claim" in item.message for item in outcome.diagnostics
    )
    assert (await page(database)).items == ()
