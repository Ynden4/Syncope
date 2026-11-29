"""Catalog ingestion and read service (ADR-0027).

One scan observes every enabled device, filters configured audio extensions,
reads metadata/hashes through a device-kind-specific reader and commits track
plus observation changes in bounded batches together with durable counters.
Already committed batches survive cancellation and failure; skipped files are
never treated as deletions.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import PurePath, PurePosixPath, PureWindowsPath

from syncope.application.catalog.errors import (
    CatalogFileError,
    CatalogOversizedFileError,
    CatalogPartialReadLimitError,
    CatalogPartialReadUnsupportedError,
    CatalogQuotaError,
    CatalogSourceChangedError,
    CatalogUnsafePathError,
)
from syncope.application.catalog.ports import (
    CatalogExecutorProtocol,
    CatalogFileReaderProtocol,
    CatalogReaderFactory,
    CatalogUnitOfWorkFactory,
)
from syncope.application.dto.catalog import (
    DEFAULT_CATALOG_LIMIT,
    MAX_CATALOG_LIMIT,
    CatalogPolicy,
    CatalogScanOutcome,
    TrackCursor,
    TrackPage,
)
from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.tasks import (
    MAX_DIAGNOSTICS,
    CatalogTaskContext,
    CatalogTaskProgress,
    TaskId,
    TaskKind,
    TaskRecord,
)
from syncope.application.errors import InvalidRequestError, UnknownTrackError
from syncope.domain.catalog.models import (
    AudioFileObservation,
    CatalogDiagnostic,
    CatalogDiagnosticKind,
    HashOutcome,
    MetadataResult,
)
from syncope.domain.devices.models import DeviceId, DeviceKind, RootRole, roles_for_path
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.devices.scan import ScanIssue
from syncope.domain.paths.models import location_keys
from syncope.domain.snapshots.models import TrackSnapshot
from syncope.domain.tracks.filters import (
    AfterTrackIdFilter,
    DeviceTrackFilter,
    LimitTrackFilter,
    TextTrackFilter,
    TrackFilter,
    TrackIdFilter,
    TrackQuery,
)
from syncope.domain.tracks.models import Track, TrackId, TrackLocationObservation
from syncope.exceptions import DomainError

Clock = Callable[[], datetime]


@dataclass(frozen=True, slots=True)
class _ProcessedFile:
    observation: AudioFileObservation
    metadata: MetadataResult
    hashes: HashOutcome


@dataclass(frozen=True, slots=True)
class _FileFailure:
    observation: AudioFileObservation
    diagnostic: CatalogDiagnostic


@dataclass(slots=True)
class _Counters:
    scanned: int = 0
    eligible: int = 0
    processed: int = 0
    created: int = 0
    updated: int = 0
    skipped: int = 0
    metadata_errors: int = 0
    hash_errors: int = 0
    processing_failures: int = 0
    last_path: str | None = None


@dataclass(slots=True)
class _Diagnostics:
    items: list[CatalogDiagnostic] = field(default_factory=list)
    dropped: int = 0

    def add(self, diagnostic: CatalogDiagnostic) -> None:
        if len(self.items) < MAX_DIAGNOSTICS:
            self.items.append(diagnostic)
        else:
            self.dropped += 1


def _extension(kind: DeviceKind, raw_path: str) -> str:
    path: PurePath = PureWindowsPath(raw_path) if kind is DeviceKind.WINDOWS else PurePosixPath(raw_path)
    return path.suffix.lower().lstrip(".")


def _basename(kind: DeviceKind, raw_path: str) -> str:
    path: PurePath = PureWindowsPath(raw_path) if kind is DeviceKind.WINDOWS else PurePosixPath(raw_path)
    return path.name


def _scan_issue_diagnostic(issue: ScanIssue) -> CatalogDiagnostic:
    return CatalogDiagnostic(
        path=issue.path,
        kind=CatalogDiagnosticKind.SCAN_ISSUE,
        message=f"{issue.kind.value}: {issue.message}",
    )


def _file_diagnostic(
    observation: AudioFileObservation,
    kind: CatalogDiagnosticKind,
    message: str,
) -> CatalogDiagnostic:
    return CatalogDiagnostic(path=observation.location.raw_path, kind=kind, message=message)


class CatalogService(CatalogExecutorProtocol):
    """Scan and read facade over the music catalog."""

    def __init__(
        self,
        uow_factory: CatalogUnitOfWorkFactory,
        reader_factory: CatalogReaderFactory,
        policy: CatalogPolicy,
        *,
        clock: Clock = lambda: datetime.now(UTC),
    ) -> None:
        self._uow_factory = uow_factory
        self._reader_factory = reader_factory
        self._policy = policy
        self._clock = clock

    # ----------------------------------------------------------------- context

    def context(self, entry: DeviceEntry) -> CatalogTaskContext:
        """Frozen effective context; the ADB serial and secrets are excluded."""
        hashing = self._policy.hashing
        return CatalogTaskContext(
            device_id=entry.device_id,
            device_name=entry.name,
            device_kind=entry.kind,
            roots=tuple((root.slot, root.raw) for root in entry.roots),
            excluded=tuple((root.slot, root.raw) for root in entry.excluded),
            audio_extensions=tuple(sorted(self._policy.audio_extensions)),
            fast_hash_bytes=hashing.fast_hash_bytes,
            full_hash_enabled=hashing.full_hash_enabled,
            batch_size=self._policy.batch_size,
            max_cache_bytes=hashing.max_cache_bytes,
            max_file_bytes=hashing.max_file_bytes,
            fingerprint=entry.fingerprint,
            tag_mode=self._policy.tag_mode,
            android_metadata_mode=self._policy.android.metadata_mode,
            android_metadata_max_bytes=self._policy.android.metadata_max_bytes,
        )

    # -------------------------------------------------------------------- scan

    async def execute(
        self,
        entry: DeviceEntry,
        device: BaseDevice,
        *,
        task_id: TaskId,
        on_progress: Callable[[CatalogTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> CatalogScanOutcome:
        """Enumerate one device and commit catalog batches atomically."""
        reader = self._reader_factory(entry, device)
        counters = _Counters()
        diagnostics = _Diagnostics()
        enumeration_complete = False
        stopped_early = False
        committed_any = False
        try:
            snapshot_result = await device.take_snapshot(None)
            enumeration_complete = snapshot_result.snapshot.complete
            for issue in snapshot_result.issues:
                diagnostics.add(_scan_issue_diagnostic(issue))
            counters.scanned = len(snapshot_result.snapshot.entries)
            descriptor = entry.device
            eligible = [
                item
                for item in snapshot_result.snapshot.entries
                if _extension(entry.kind, item.location.raw_path) in self._policy.audio_extensions
                and descriptor is not None
                and RootRole.TRACKS in roles_for_path(descriptor, item.location.raw_path)
            ]
            counters.eligible = len(eligible)
            semaphore = asyncio.Semaphore(self._policy.hashing.concurrent_workers)
            batch_size = self._policy.batch_size
            for start in range(0, len(eligible), batch_size):
                if is_stopping():
                    stopped_early = True
                    break
                chunk = eligible[start : start + batch_size]
                tasks = [
                    asyncio.create_task(self._process_one(item, entry.kind, reader, semaphore, is_stopping))
                    for item in chunk
                ]
                try:
                    results = await asyncio.gather(*tasks)
                except BaseException:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    raise
                processed = [result for result in results if result is not None]
                if len(processed) != len(results):
                    stopped_early = True
                if not processed:
                    if stopped_early:
                        break
                    continue
                _, cancelled = await self._drain(
                    self._commit_batch(
                        processed,
                        entry,
                        task_id,
                        counters,
                        diagnostics,
                        on_progress,
                    )
                )
                committed_any = True
                if cancelled:
                    raise asyncio.CancelledError
                if stopped_early:
                    break
            if stopped_early:
                counters.processing_failures += 1
            elif not committed_any:
                _, cancelled = await self._drain(self._write_progress_only(task_id, counters, on_progress))
                if cancelled:
                    raise asyncio.CancelledError
        finally:
            await self._close_reader(reader)
        return CatalogScanOutcome(
            scanned=counters.scanned,
            eligible=counters.eligible,
            processed=counters.processed,
            created=counters.created,
            updated=counters.updated,
            skipped=counters.skipped,
            metadata_errors=counters.metadata_errors,
            hash_errors=counters.hash_errors,
            processing_failures=counters.processing_failures,
            enumeration_complete=enumeration_complete and not stopped_early,
            diagnostics=tuple(diagnostics.items),
            dropped_diagnostics=diagnostics.dropped,
        )

    async def _process_one(
        self,
        item: TrackSnapshot,
        kind: DeviceKind,
        reader: CatalogFileReaderProtocol,
        semaphore: asyncio.Semaphore,
        is_stopping: Callable[[], bool],
    ) -> _ProcessedFile | _FileFailure | None:
        async with semaphore:
            if is_stopping():
                return None
            extension = _extension(kind, item.location.raw_path)
            observation = AudioFileObservation(
                location=item.location,
                extension=extension,
                size=item.size,
                modified_at=item.modified_at,
            )
            try:
                async with reader.open_session(
                    observation,
                    max_file_bytes=self._policy.hashing.max_file_bytes,
                ) as session:
                    metadata = await session.metadata()
                    if not metadata.ok:
                        return _ProcessedFile(observation=observation, metadata=metadata, hashes=HashOutcome())
                    hashes = await session.hashes(
                        fast_hash_bytes=self._policy.hashing.fast_hash_bytes,
                        full_hash_enabled=self._policy.hashing.full_hash_enabled,
                    )
                    return _ProcessedFile(observation=observation, metadata=metadata, hashes=hashes)
            except CatalogSourceChangedError as exc:
                return _FileFailure(
                    observation, _file_diagnostic(observation, CatalogDiagnosticKind.SOURCE_CHANGED, str(exc))
                )
            except CatalogPartialReadLimitError as exc:
                return _FileFailure(
                    observation, _file_diagnostic(observation, CatalogDiagnosticKind.PARTIAL_READ_LIMIT, str(exc))
                )
            except CatalogPartialReadUnsupportedError as exc:
                return _FileFailure(
                    observation,
                    _file_diagnostic(observation, CatalogDiagnosticKind.PARTIAL_READ_UNSUPPORTED, str(exc)),
                )
            except CatalogOversizedFileError as exc:
                return _FileFailure(
                    observation, _file_diagnostic(observation, CatalogDiagnosticKind.OVERSIZED_FILE, str(exc))
                )
            except CatalogQuotaError as exc:
                return _FileFailure(
                    observation, _file_diagnostic(observation, CatalogDiagnosticKind.CACHE_QUOTA, str(exc))
                )
            except CatalogUnsafePathError as exc:
                return _FileFailure(
                    observation, _file_diagnostic(observation, CatalogDiagnosticKind.UNSAFE_PATH, str(exc))
                )
            except CatalogFileError as exc:
                return _FileFailure(
                    observation, _file_diagnostic(observation, CatalogDiagnosticKind.IO_ERROR, str(exc))
                )
            except OSError as exc:
                return _FileFailure(
                    observation,
                    _file_diagnostic(
                        observation, CatalogDiagnosticKind.IO_ERROR, f"local read failed ({type(exc).__name__})"
                    ),
                )

    async def _write_progress_only(
        self,
        task_id: TaskId,
        counters: _Counters,
        on_progress: Callable[[CatalogTaskProgress], None],
    ) -> None:
        """Persist enumeration counters even when no track batch was needed."""
        now = self._clock()
        progress = self._progress(counters)
        async with self._uow_factory() as uow:
            await uow.tasks.write_progress(task_id, progress, now)
            await uow.commit()
        on_progress(progress)

    async def _commit_batch(
        self,
        results: Sequence[_ProcessedFile | _FileFailure],
        entry: DeviceEntry,
        task_id: TaskId,
        counters: _Counters,
        diagnostics: _Diagnostics,
        on_progress: Callable[[CatalogTaskProgress], None],
    ) -> None:
        now = self._clock()
        created: list[Track] = []
        updated: list[Track] = []
        async with self._uow_factory() as uow:
            keys = self._physical_keys(results)
            existing = await uow.catalog.lookup_locations(keys)
            for result in results:
                if isinstance(result, _FileFailure):
                    counters.skipped += 1
                    counters.processing_failures += 1
                    diagnostics.add(result.diagnostic)
                    counters.last_path = result.observation.location.raw_path
                    continue
                metadata = result.metadata
                counters.last_path = result.observation.location.raw_path
                if not metadata.ok:
                    counters.skipped += 1
                    counters.metadata_errors += 1
                    counters.processing_failures += 1
                    if metadata.diagnostics:
                        for diagnostic in metadata.diagnostics:
                            diagnostics.add(diagnostic)
                    else:
                        diagnostics.add(
                            _file_diagnostic(
                                result.observation,
                                CatalogDiagnosticKind.METADATA_ERROR,
                                f"metadata status: {metadata.status.value}",
                            )
                        )
                    continue
                counters.processed += 1
                for diagnostic in metadata.diagnostics:
                    diagnostics.add(diagnostic)
                if result.hashes.errors:
                    counters.hash_errors += result.hashes.errors
                    counters.processing_failures += result.hashes.errors
                    for diagnostic in result.hashes.diagnostics:
                        diagnostics.add(diagnostic)
                key = self._key_for(result.observation)
                if key is None:
                    counters.skipped += 1
                    counters.processing_failures += 1
                    diagnostics.add(
                        _file_diagnostic(
                            result.observation,
                            CatalogDiagnosticKind.UNSAFE_PATH,
                            "path cannot be represented as a physical key",
                        )
                    )
                    continue
                track = existing.get((key[0].value, key[1]))
                if track is not None:
                    if track.is_deleted:
                        counters.skipped += 1
                        diagnostics.add(
                            _file_diagnostic(
                                result.observation,
                                CatalogDiagnosticKind.DELETED_TRACK_OBSERVED,
                                "path belongs to a soft-deleted track; the tombstone is preserved",
                            )
                        )
                        continue
                    if track.locations is not None and len(track.locations) > 1:
                        counters.skipped += 1
                        diagnostics.add(
                            _file_diagnostic(
                                result.observation,
                                CatalogDiagnosticKind.LEGACY_MULTI_LOCATION,
                                "legacy track has several locations; shared metadata was not overwritten",
                            )
                        )
                        continue
                    updated.append(self._updated_track(track, result, entry.kind, task_id, now))
                    counters.updated += 1
                else:
                    created.append(self._new_track(result, entry.kind, task_id, now))
                    counters.created += 1
            await uow.catalog.apply_batch(created, updated)
            progress = self._progress(counters)
            await uow.tasks.write_progress(task_id, progress, now)
            await uow.commit()
        on_progress(progress)

    def _physical_keys(
        self,
        results: Sequence[_ProcessedFile | _FileFailure],
    ) -> list[tuple[DeviceId, str]]:
        keys: list[tuple[DeviceId, str]] = []
        for result in results:
            key = self._key_for(result.observation)
            if key is not None:
                keys.append(key)
        return keys

    @staticmethod
    def _key_for(observation: AudioFileObservation) -> tuple[DeviceId, str] | None:
        try:
            return observation.location.device_id, location_keys(observation.location).path_key
        except DomainError:
            return None

    def _new_track(self, result: _ProcessedFile, kind: DeviceKind, task_id: TaskId, now: datetime) -> Track:
        assert result.metadata.metadata is not None
        metadata = result.metadata.metadata
        observation = self._location_observation(result, task_id, now)
        return Track(
            filename=_basename(kind, result.observation.location.raw_path),
            duration=metadata.duration,
            tags=metadata.tags,
            locations=frozenset({result.observation.location}),
            observations=(observation,),
        )

    def _updated_track(
        self,
        track: Track,
        result: _ProcessedFile,
        kind: DeviceKind,
        task_id: TaskId,
        now: datetime,
    ) -> Track:
        assert result.metadata.metadata is not None
        metadata = result.metadata.metadata
        observation = self._location_observation(result, task_id, now)
        return Track(
            filename=_basename(kind, result.observation.location.raw_path),
            duration=metadata.duration,
            tags=metadata.tags,
            locations=frozenset({result.observation.location}),
            track_id=track.track_id,
            is_deleted=False,
            observations=(observation,),
        )

    @staticmethod
    def _location_observation(result: _ProcessedFile, task_id: TaskId, now: datetime) -> TrackLocationObservation:
        return TrackLocationObservation(
            location=result.observation.location,
            size=result.observation.size,
            modified_at=result.observation.modified_at,
            last_observed_at=now,
            source_task_id=task_id.value,
            fast_hash=result.hashes.fast,
            full_hash=result.hashes.full,
        )

    @staticmethod
    def _progress(counters: _Counters) -> CatalogTaskProgress:
        return CatalogTaskProgress(
            scanned=counters.scanned,
            eligible=counters.eligible,
            processed=counters.processed,
            created=counters.created,
            updated=counters.updated,
            skipped=counters.skipped,
            metadata_errors=counters.metadata_errors,
            hash_errors=counters.hash_errors,
            path=counters.last_path,
        )

    async def _drain[T](self, operation: Awaitable[T]) -> tuple[T, bool]:
        """Wait for a commit/cleanup even if cancellation arrives; report it after."""
        task: asyncio.Future[T] = asyncio.ensure_future(operation)
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        return task.result(), cancelled

    async def _close_reader(self, reader: CatalogFileReaderProtocol) -> None:
        task = asyncio.create_task(reader.aclose())
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    # -------------------------------------------------------------------- read

    async def list_tracks(
        self,
        *,
        device_id: DeviceId | None = None,
        limit: int = DEFAULT_CATALOG_LIMIT,
        cursor: TrackCursor | None = None,
        include_deleted: bool = False,
    ) -> TrackPage:
        """Stable TrackId ASC pagination; no full-database materialization."""
        return await self._page(
            filters=() if device_id is None else (DeviceTrackFilter(device_id),),
            limit=limit,
            cursor=cursor,
            include_deleted=include_deleted,
        )

    async def search_tracks(
        self,
        text: str,
        *,
        device_id: DeviceId | None = None,
        limit: int = DEFAULT_CATALOG_LIMIT,
        cursor: TrackCursor | None = None,
        include_deleted: bool = False,
    ) -> TrackPage:
        """Literal case-insensitive substring over artist/title/album/filename."""
        if not isinstance(text, str) or not text.strip():
            raise InvalidRequestError("search text must not be empty")
        filters = (
            (TextTrackFilter(text),) if device_id is None else (TextTrackFilter(text), DeviceTrackFilter(device_id))
        )
        return await self._page(filters=filters, limit=limit, cursor=cursor, include_deleted=include_deleted)

    async def get_track(self, track_id: TrackId) -> Track:
        """One track by stable identity, including a soft-deleted tombstone."""
        if not isinstance(track_id, TrackId):
            raise InvalidRequestError("track id must be a TrackId")
        async with self._uow_factory() as uow:
            found = await uow.tracks.find(TrackQuery(filters=(TrackIdFilter(track_id),), include_deleted=True))
        if not found.tracks:
            raise UnknownTrackError(f"unknown track id: {track_id.value}")
        return found.tracks[0]

    async def latest_catalog_task(self, device_id: DeviceId | None = None) -> TaskRecord | None:
        """Newest catalog scan summary for read output."""
        async with self._uow_factory() as uow:
            if device_id is not None:
                return await uow.tasks.latest_for_device(device_id, kind=TaskKind.CATALOG_SCAN)
            return await uow.tasks.latest(TaskKind.CATALOG_SCAN)

    async def _page(
        self,
        *,
        filters: tuple[TrackFilter, ...],
        limit: int,
        cursor: TrackCursor | None,
        include_deleted: bool,
    ) -> TrackPage:
        if type(limit) is not int or not 1 <= limit <= MAX_CATALOG_LIMIT:
            raise InvalidRequestError(f"limit must be between 1 and {MAX_CATALOG_LIMIT}")
        query_filters: list[TrackFilter] = list(filters)
        if cursor is not None:
            query_filters.append(AfterTrackIdFilter(cursor.track_id))
        query_filters.append(LimitTrackFilter(limit + 1))
        async with self._uow_factory() as uow:
            found = await uow.tracks.find(TrackQuery(filters=tuple(query_filters), include_deleted=include_deleted))
        items = found.tracks
        next_cursor = None
        if len(items) > limit:
            items = items[:limit]
            next_cursor = TrackCursor(items[-1].track_id)
        return TrackPage(items=tuple(items), next_cursor=next_cursor)


__all__ = ["CatalogService"]
