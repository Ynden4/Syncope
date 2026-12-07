"""Playlist discovery and M3U8 ingestion (playlist ingestion slice).

One scan takes a single device snapshot, reads supported `.m3u8` files
sequentially through a verified reader, resolves entries lexically before any
database work and commits each file together with its durable checkpoint.
A file that fails to parse or resolve never replaces a previously imported
copy; already committed files survive cancellation and later failure.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import PurePath, PurePosixPath, PureWindowsPath

from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.playlists import (
    DEFAULT_PLAYLIST_LIMIT,
    MAX_PLAYLIST_LIMIT,
    PlaylistCursor,
    PlaylistDetails,
    PlaylistDiagnostic,
    PlaylistPage,
    PlaylistScanOutcome,
    PlaylistScanPolicy,
)
from syncope.application.dto.tasks import (
    MAX_DIAGNOSTICS,
    PlaylistTaskContext,
    PlaylistTaskProgress,
    TaskId,
)
from syncope.application.errors import InvalidRequestError
from syncope.application.playlists.errors import (
    PlaylistFileError,
    PlaylistReadError,
    PlaylistScanError,
    PlaylistSourceChangedError,
    PlaylistTooLargeError,
    PlaylistTransportError,
    PlaylistUnsafePathError,
    UnknownPlaylistError,
)
from syncope.application.playlists.ports import (
    PlaylistFileReaderProtocol,
    PlaylistReaderFactory,
    PlaylistUnitOfWorkFactory,
    PlaylistUnitOfWorkProtocol,
)
from syncope.domain.devices.models import Device, DeviceId, DeviceKind
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.devices.scan import FilePrecondition, ScanIssue
from syncope.domain.paths.models import DeviceLocation, RelativePath, location_keys
from syncope.domain.paths.normalize import to_canonical
from syncope.domain.playlists.errors import (
    InvalidM3U8Error,
    InvalidPlaylistEncodingError,
    InvalidPlaylistPathError,
    TooManyPlaylistEntriesError,
    UnsupportedHlsPlaylistError,
    UnsupportedPlaylistReferenceError,
)
from syncope.domain.playlists.m3u8 import M3U8Entry, parse_m3u8
from syncope.domain.playlists.models import (
    Playlist,
    PlaylistDiagnosticKind,
    PlaylistFormat,
    PlaylistId,
)
from syncope.domain.playlists.paths import resolve_playlist_entry, validate_playlist_location
from syncope.domain.playlists.publish import CLAIM_PREFIX, parse_claim
from syncope.domain.snapshots.models import TrackSnapshot
from syncope.domain.tracks.models import Track, TrackList
from syncope.exceptions import DomainError

Clock = Callable[[], datetime]
_CATALOG_LOOKUP_CHUNK = 500
_SUPPORTED_EXTENSION = "m3u8"


@dataclass(frozen=True, slots=True)
class _Observation:
    location: DeviceLocation
    size: int
    modified_at: datetime
    extension: str


@dataclass(frozen=True, slots=True)
class _PreparedLine:
    line_number: int
    key: tuple[str, str]
    location: DeviceLocation


@dataclass(slots=True)
class _Counters:
    scanned: int = 0
    candidates: int = 0
    processed: int = 0
    created: int = 0
    updated: int = 0
    skipped: int = 0
    entries_resolved: int = 0
    entries_skipped: int = 0
    last_path: str | None = None


@dataclass(slots=True)
class _Diagnostics:
    items: list[PlaylistDiagnostic] = field(default_factory=list)
    dropped: int = 0

    def add(
        self,
        kind: PlaylistDiagnosticKind,
        path: str,
        message: str,
        *,
        line: int | None = None,
    ) -> None:
        diagnostic = PlaylistDiagnostic(code=kind, path=path, message=message, line=line)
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


def _stem(kind: DeviceKind, raw_path: str) -> str:
    path: PurePath = PureWindowsPath(raw_path) if kind is DeviceKind.WINDOWS else PurePosixPath(raw_path)
    return path.stem


def _scan_issue(issue: ScanIssue) -> PlaylistDiagnostic:
    return PlaylistDiagnostic(
        code=PlaylistDiagnosticKind.SCAN_ISSUE,
        path=issue.path,
        message=f"{issue.kind.value}: {issue.message}",
    )


def _read_error_kind(exc: PlaylistFileError) -> PlaylistDiagnosticKind:
    if isinstance(exc, PlaylistTooLargeError):
        return PlaylistDiagnosticKind.FILE_TOO_LARGE
    if isinstance(exc, PlaylistSourceChangedError):
        return PlaylistDiagnosticKind.SOURCE_CHANGED
    if isinstance(exc, PlaylistUnsafePathError):
        return PlaylistDiagnosticKind.READ_ERROR
    if isinstance(exc, PlaylistReadError):
        return PlaylistDiagnosticKind.READ_ERROR
    return PlaylistDiagnosticKind.READ_ERROR


def _parse_error_kind(exc: InvalidM3U8Error) -> PlaylistDiagnosticKind:
    if isinstance(exc, InvalidPlaylistEncodingError):
        return PlaylistDiagnosticKind.INVALID_ENCODING
    if isinstance(exc, TooManyPlaylistEntriesError):
        return PlaylistDiagnosticKind.TOO_MANY_ENTRIES
    if isinstance(exc, UnsupportedHlsPlaylistError):
        return PlaylistDiagnosticKind.UNSUPPORTED_HLS
    return PlaylistDiagnosticKind.INVALID_ENCODING


class PlaylistService:
    """Scan and read facade over playlist copies."""

    def __init__(
        self,
        uow_factory: PlaylistUnitOfWorkFactory,
        reader_factory: PlaylistReaderFactory,
        policy: PlaylistScanPolicy,
        *,
        clock: Clock = lambda: datetime.now(UTC),
    ) -> None:
        self._uow_factory = uow_factory
        self._reader_factory = reader_factory
        self._policy = policy
        self._clock = clock

    # ----------------------------------------------------------------- context

    def context(self, entry: DeviceEntry) -> PlaylistTaskContext:
        """Frozen effective context; the ADB serial and secrets are excluded."""
        return PlaylistTaskContext(
            device_id=entry.device_id,
            device_name=entry.name,
            device_kind=entry.kind,
            roots=tuple((root.slot, root.raw) for root in entry.roots),
            excluded=tuple((root.slot, root.raw) for root in entry.excluded),
            extensions=tuple(sorted(self._policy.extensions)),
            max_file_bytes=self._policy.max_file_bytes,
            max_entries=self._policy.max_entries,
            fingerprint=entry.fingerprint,
        )

    # -------------------------------------------------------------------- scan

    async def execute(
        self,
        entry: DeviceEntry,
        device: BaseDevice,
        *,
        task_id: TaskId,
        on_progress: Callable[[PlaylistTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> PlaylistScanOutcome:
        """Enumerate one device and import supported playlist files sequentially."""
        descriptor = entry.device
        if descriptor is None:
            raise PlaylistScanError(f"device {entry.device_id.value!r} has no usable descriptor")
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
                diagnostics.items.append(_scan_issue(issue))
                if len(diagnostics.items) > MAX_DIAGNOSTICS:
                    diagnostics.items.pop()
                    diagnostics.dropped += 1
            groups = self._group(descriptor.kind, snapshot_result.snapshot.entries)
            counters.scanned = len(groups)
            candidates: list[tuple[tuple[str, str], list[_Observation]]] = []
            for key, group in sorted(groups.items()):
                representative = self._representative(group)
                if representative is None or representative.extension not in self._policy.extensions:
                    continue
                try:
                    validate_playlist_location(descriptor, representative.location)
                except DomainError as exc:
                    diagnostics.add(
                        PlaylistDiagnosticKind.INVALID_PATH,
                        representative.location.raw_path,
                        f"playlist path is not in a playlists-role root: {exc}",
                    )
                    continue
                candidates.append((key, group))
            counters.candidates = len(candidates)
            for _, group in candidates:
                if is_stopping():
                    stopped_early = True
                    break
                observation, conflict = self._select(group)
                if observation is None:
                    continue
                if conflict:
                    committed = await self._skip(
                        task_id,
                        counters,
                        diagnostics,
                        observation,
                        PlaylistDiagnosticKind.CONFLICTING_OBSERVATION,
                        "several snapshot facts describe one physical path",
                        on_progress,
                    )
                elif observation.extension != _SUPPORTED_EXTENSION:
                    committed = await self._skip(
                        task_id,
                        counters,
                        diagnostics,
                        observation,
                        PlaylistDiagnosticKind.UNSUPPORTED_FORMAT,
                        f"extension {observation.extension!r} is enabled but not supported by this slice",
                        on_progress,
                    )
                elif observation.size > self._policy.max_file_bytes:
                    committed = await self._skip(
                        task_id,
                        counters,
                        diagnostics,
                        observation,
                        PlaylistDiagnosticKind.FILE_TOO_LARGE,
                        f"playlist exceeds the {self._policy.max_file_bytes}-byte limit",
                        on_progress,
                    )
                else:
                    canonical = to_canonical(observation.location, descriptor)
                    if canonical is None:
                        committed = await self._skip(
                            task_id,
                            counters,
                            diagnostics,
                            observation,
                            PlaylistDiagnosticKind.INVALID_PATH,
                            "playlist location cannot be represented as a managed path",
                            on_progress,
                        )
                    else:
                        committed = await self._import_file(
                            entry=entry,
                            descriptor=descriptor,
                            observation=observation,
                            canonical_path=canonical.path,
                            reader=reader,
                            task_id=task_id,
                            counters=counters,
                            diagnostics=diagnostics,
                            on_progress=on_progress,
                            is_stopping=is_stopping,
                        )
                if not committed:
                    stopped_early = True
                    break
                committed_any = True
            if not stopped_early and not committed_any and not is_stopping():
                committed, cancelled = await self._drain(self._checkpoint(task_id, counters, on_progress))
                if cancelled:
                    raise asyncio.CancelledError
                committed_any = committed
        finally:
            await self._close_reader(reader)
        return PlaylistScanOutcome(
            scanned=counters.scanned,
            candidates=counters.candidates,
            processed=counters.processed,
            created=counters.created,
            updated=counters.updated,
            skipped=counters.skipped,
            entries_resolved=counters.entries_resolved,
            entries_skipped=counters.entries_skipped,
            enumeration_complete=enumeration_complete and not stopped_early,
            diagnostics=tuple(diagnostics.items),
            dropped_diagnostics=diagnostics.dropped,
        )

    # --------------------------------------------------------------- ingestion

    async def _import_file(
        self,
        *,
        entry: DeviceEntry,
        descriptor: Device,
        observation: _Observation,
        canonical_path: RelativePath,
        reader: PlaylistFileReaderProtocol,
        task_id: TaskId,
        counters: _Counters,
        diagnostics: _Diagnostics,
        on_progress: Callable[[PlaylistTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> bool:
        raw_path = observation.location.raw_path
        try:
            data = await reader.read(
                observation.location,
                FilePrecondition(size=observation.size, modified_at=observation.modified_at),
                max_bytes=self._policy.max_file_bytes,
            )
        except PlaylistTransportError:
            raise
        except PlaylistFileError as exc:
            return await self._skip(
                task_id,
                counters,
                diagnostics,
                observation,
                _read_error_kind(exc),
                str(exc),
                on_progress,
            )
        if len(data) > self._policy.max_file_bytes:
            return await self._skip(
                task_id,
                counters,
                diagnostics,
                observation,
                PlaylistDiagnosticKind.FILE_TOO_LARGE,
                f"playlist exceeds the {self._policy.max_file_bytes}-byte limit",
                on_progress,
            )
        if parse_claim(data) is not None or data.startswith(CLAIM_PREFIX):
            return await self._skip(
                task_id,
                counters,
                diagnostics,
                observation,
                PlaylistDiagnosticKind.SCAN_ISSUE,
                "unfinished playlist create claim",
                on_progress,
            )
        try:
            lines = parse_m3u8(data, max_entries=self._policy.max_entries)
        except InvalidPlaylistPathError as exc:
            return await self._skip(
                task_id,
                counters,
                diagnostics,
                observation,
                PlaylistDiagnosticKind.INVALID_PATH,
                str(exc),
                on_progress,
            )
        except InvalidM3U8Error as exc:
            return await self._skip(
                task_id,
                counters,
                diagnostics,
                observation,
                _parse_error_kind(exc),
                str(exc),
                on_progress,
            )
        prepared: list[_PreparedLine] = []
        for line in lines:
            try:
                location = resolve_playlist_entry(
                    line.text,
                    device=descriptor,
                    playlist_location=observation.location,
                )
                keys = location_keys(location)
            except UnsupportedPlaylistReferenceError as exc:
                counters.entries_skipped += 1
                diagnostics.add(
                    PlaylistDiagnosticKind.UNSUPPORTED_REFERENCE,
                    raw_path,
                    str(exc),
                    line=line.line_number,
                )
                continue
            except (InvalidPlaylistPathError, DomainError) as exc:
                counters.entries_skipped += 1
                diagnostics.add(
                    PlaylistDiagnosticKind.INVALID_PATH,
                    raw_path,
                    str(exc),
                    line=line.line_number,
                )
                continue
            prepared.append(
                _PreparedLine(
                    line_number=line.line_number,
                    key=(location.device_id.value, keys.path_key),
                    location=location,
                )
            )
        if is_stopping():
            return False
        return await self._commit_file(
            entry=entry,
            observation=observation,
            canonical_path=canonical_path,
            lines=lines,
            prepared=prepared,
            task_id=task_id,
            counters=counters,
            diagnostics=diagnostics,
            on_progress=on_progress,
        )

    async def _commit_file(
        self,
        *,
        entry: DeviceEntry,
        observation: _Observation,
        canonical_path: RelativePath,
        lines: Sequence[M3U8Entry],
        prepared: Sequence[_PreparedLine],
        task_id: TaskId,
        counters: _Counters,
        diagnostics: _Diagnostics,
        on_progress: Callable[[PlaylistTaskProgress], None],
    ) -> bool:
        raw_path = observation.location.raw_path

        async def operation() -> bool:
            now = self._clock()
            async with self._uow_factory() as uow:
                owners = await self._lookup(uow, prepared)
                saved: list[Track] = []
                for item in prepared:
                    track = owners.get(item.key)
                    if track is None:
                        counters.entries_skipped += 1
                        diagnostics.add(
                            PlaylistDiagnosticKind.TRACK_NOT_FOUND,
                            raw_path,
                            "track is not in the catalog; run "
                            f"`catalog scan {entry.device_id.value}` and repeat `playlists scan`",
                            line=item.line_number,
                        )
                        continue
                    if track.is_deleted:
                        counters.entries_skipped += 1
                        diagnostics.add(
                            PlaylistDiagnosticKind.TRACK_DELETED,
                            raw_path,
                            "track is soft-deleted and is not restored by a playlist import",
                            line=item.line_number,
                        )
                        continue
                    saved.append(track)
                if lines and not saved:
                    counters.skipped += 1
                    counters.processed += 1
                    counters.last_path = raw_path
                    diagnostics.add(
                        PlaylistDiagnosticKind.NO_RESOLVED_ENTRIES,
                        raw_path,
                        "none of the playlist entries resolved to a catalog track",
                    )
                    return await self._commit_progress(uow, task_id, counters, now, on_progress)
                existing = await uow.playlists.find_id_by_location(observation.location)
                playlist = Playlist(
                    name=_stem(entry.kind, raw_path),
                    filename=_basename(entry.kind, raw_path),
                    tracks=TrackList(saved),
                    relative_path=canonical_path,
                    location=observation.location,
                    format=PlaylistFormat.M3U8,
                    playlist_id=existing if existing is not None else PlaylistId(),
                )
                if existing is None:
                    await uow.playlists.add_playlists([playlist])
                    counters.created += 1
                else:
                    await uow.playlists.save_playlists([playlist])
                    counters.updated += 1
                counters.processed += 1
                counters.entries_resolved += len(saved)
                counters.last_path = raw_path
                return await self._commit_progress(uow, task_id, counters, now, on_progress)

        committed, cancelled = await self._drain(operation())
        if cancelled:
            raise asyncio.CancelledError
        return committed

    async def _lookup(
        self,
        uow: PlaylistUnitOfWorkProtocol,
        prepared: Sequence[_PreparedLine],
    ) -> Mapping[tuple[str, str], Track]:
        unique: dict[tuple[str, str], tuple[DeviceId, str]] = {}
        for item in prepared:
            unique.setdefault(item.key, (DeviceId(item.key[0]), item.key[1]))
        owners: dict[tuple[str, str], Track] = {}
        pairs = list(unique.values())
        for start in range(0, len(pairs), _CATALOG_LOOKUP_CHUNK):
            chunk = pairs[start : start + _CATALOG_LOOKUP_CHUNK]
            owners.update(await uow.catalog.lookup_locations(chunk))
        return owners

    async def _skip(
        self,
        task_id: TaskId,
        counters: _Counters,
        diagnostics: _Diagnostics,
        observation: _Observation,
        kind: PlaylistDiagnosticKind,
        message: str,
        on_progress: Callable[[PlaylistTaskProgress], None],
    ) -> bool:
        counters.skipped += 1
        counters.processed += 1
        counters.last_path = observation.location.raw_path
        diagnostics.add(kind, observation.location.raw_path, message)
        return await self._checkpoint(task_id, counters, on_progress)

    async def _checkpoint(
        self,
        task_id: TaskId,
        counters: _Counters,
        on_progress: Callable[[PlaylistTaskProgress], None],
    ) -> bool:
        async def operation() -> bool:
            now = self._clock()
            async with self._uow_factory() as uow:
                return await self._commit_progress(uow, task_id, counters, now, on_progress)

        committed, cancelled = await self._drain(operation())
        if cancelled:
            raise asyncio.CancelledError
        return committed

    async def _commit_progress(
        self,
        uow: PlaylistUnitOfWorkProtocol,
        task_id: TaskId,
        counters: _Counters,
        now: datetime,
        on_progress: Callable[[PlaylistTaskProgress], None],
    ) -> bool:
        progress = self._progress(counters)
        if not await uow.tasks.write_progress(task_id, progress, now):
            await uow.rollback()
            return False
        await uow.commit()
        on_progress(progress)
        return True

    @staticmethod
    def _group(kind: DeviceKind, entries: Sequence[TrackSnapshot]) -> dict[tuple[str, str], list[_Observation]]:
        groups: dict[tuple[str, str], list[_Observation]] = {}
        for entry in entries:
            keys = location_keys(entry.location)
            key = (entry.location.device_id.value, keys.path_key)
            groups.setdefault(key, []).append(
                _Observation(
                    location=entry.location,
                    size=entry.size,
                    modified_at=entry.modified_at,
                    extension=_extension(kind, entry.location.raw_path),
                )
            )
        return groups

    @staticmethod
    def _representative(group: Sequence[_Observation]) -> _Observation | None:
        if not group:
            return None
        return min(group, key=lambda item: item.location.raw_path)

    @classmethod
    def _select(cls, group: Sequence[_Observation]) -> tuple[_Observation | None, bool]:
        representative = cls._representative(group)
        if representative is None:
            return None, False
        facts = {(item.size, item.modified_at, item.extension) for item in group}
        return representative, len(facts) > 1

    @staticmethod
    def _progress(counters: _Counters) -> PlaylistTaskProgress:
        return PlaylistTaskProgress(
            scanned=counters.scanned,
            candidates=counters.candidates,
            processed=counters.processed,
            created=counters.created,
            updated=counters.updated,
            skipped=counters.skipped,
            entries_resolved=counters.entries_resolved,
            entries_skipped=counters.entries_skipped,
            path=counters.last_path,
        )

    async def _drain[T](self, operation: Awaitable[T]) -> tuple[T, bool]:
        """Wait for a commit/checkpoint even if cancellation arrives; report it after."""
        task: asyncio.Future[T] = asyncio.ensure_future(operation)
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        return task.result(), cancelled

    async def _close_reader(self, reader: PlaylistFileReaderProtocol) -> None:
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

    async def list_playlists(
        self,
        *,
        device_id: DeviceId | None = None,
        limit: int = DEFAULT_PLAYLIST_LIMIT,
        cursor: PlaylistCursor | None = None,
    ) -> PlaylistPage:
        """Stable PlaylistId ASC pagination; no full-database materialization."""
        if type(limit) is not int or not 1 <= limit <= MAX_PLAYLIST_LIMIT:
            raise InvalidRequestError(f"limit must be between 1 and {MAX_PLAYLIST_LIMIT}")
        async with self._uow_factory() as uow:
            return await uow.playlist_reads.list_page(device_id=device_id, limit=limit, cursor=cursor)

    async def get_playlist(self, playlist_id: PlaylistId) -> PlaylistDetails:
        """One playlist with ordered `(position, track_id)` entries."""
        if not isinstance(playlist_id, PlaylistId):
            raise InvalidRequestError("playlist id must be a PlaylistId")
        async with self._uow_factory() as uow:
            details = await uow.playlist_reads.get_details(playlist_id)
        if details is None:
            raise UnknownPlaylistError(f"unknown playlist id: {playlist_id.value}")
        return details


__all__ = ["PlaylistService"]
