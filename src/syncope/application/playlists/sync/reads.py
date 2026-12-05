"""Verified playlist reads and translation for the playlist sync slice.

Playlist bytes, not the imported SQLite entry subset, define the source order.
Every file is observed with exact facts, read through the guarded reader,
hashed, parsed and resolved lexically before catalog owners and live audio
files are checked. Cross-device translation prefers the exact canonical route,
then a verified matching candidate with identical full content.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol, Self

from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.playlists import PlaylistCursor, PlaylistDetails, PlaylistHeader, PlaylistPage
from syncope.application.dto.tasks import TaskId
from syncope.application.evidence import HashingBudget, TransportEvidenceReader, full_sha256
from syncope.application.matching.ports import MatchingOutcome, MatchingSideScope, MatchSide
from syncope.application.matching.service import MatchingService
from syncope.application.playlists.ports import PlaylistReaderFactory
from syncope.application.playlists.sync.discovery import (
    MAX_HEADERS_PER_SIDE,
    MAX_VERIFIED_READ_BYTES,
    DiscoveryLimitError,
)
from syncope.application.playlists.sync.models import (
    AudioGuard,
    CopyProjection,
    PlaylistSyncError,
    ProjectedCopy,
    TrackOccurrence,
)
from syncope.domain.devices.models import Device, DeviceId, RootRole, non_track_roots, roles_for_path, track_roots
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import CanonicalPath, DeviceLocation, location_keys
from syncope.domain.paths.normalize import location_in_root, to_canonical
from syncope.domain.playlists.models import PlaylistFormat, PlaylistId
from syncope.domain.playlists.paths import resolve_playlist_entry, validate_playlist_location
from syncope.domain.playlists.render import parse_renderable_m3u8
from syncope.domain.sync.models import FileEvidence
from syncope.domain.tracks.filters import TrackIdFilter, TrackQuery
from syncope.domain.tracks.models import HASH_ALGORITHM_VERSION, Track
from syncope.domain.tracks.protocols import TrackRepositoryProtocol
from syncope.exceptions import DomainError

MAX_PLAYLIST_FILE_BYTES = 4 * 1024 * 1024
MAX_PLAYLIST_ENTRIES = 50_000
CATALOG_LOOKUP_CHUNK = 500
_DIGEST_HEX = 64


class PlaylistSyncReadError(PlaylistSyncError):
    """A playlist copy could not be read or resolved as one exact source."""


class PlaylistCopyMissingError(PlaylistSyncReadError):
    """The selected playlist file does not exist as a regular managed file."""


class PlaylistCopyChangedError(PlaylistSyncReadError):
    """The playlist changed between observation and verified reading."""


class PlaylistCopyUnresolvedError(PlaylistSyncReadError):
    """One playlist line has no single nondeleted catalog owner or live file."""

    def __init__(self, message: str, *, line: int | None = None) -> None:
        super().__init__(message)
        self.line = line


class PlaylistTranslationError(PlaylistSyncError):
    """A cross-device route is missing, contradictory or not content-verified."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        if code not in ("track_missing", "track_ambiguous"):
            raise ValueError("translation error code must be track_missing or track_ambiguous")
        self.code = code


class PlaylistSyncReadUnitOfWorkProtocol(Protocol):
    """Local transaction contract required by verified playlist reads."""

    playlist_reads: PlaylistReadRepository
    catalog: CatalogOwnerLookup
    tracks: TrackRepositoryProtocol

    async def __aenter__(self) -> Self: ...

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None: ...

    async def begin_read(self) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


class PlaylistReadRepository(Protocol):
    async def list_page(
        self,
        *,
        device_id: DeviceId | None,
        limit: int,
        cursor: PlaylistCursor | None,
    ) -> PlaylistPage: ...

    async def get_details(self, playlist_id: PlaylistId) -> PlaylistDetails | None: ...


class CatalogOwnerLookup(Protocol):
    async def lookup_locations(self, keys: Sequence[tuple[DeviceId, str]]) -> Mapping[tuple[str, str], Track]: ...

    async def lookup_unique_full_digests(
        self,
        digests: Sequence[str],
        *,
        scopes: Sequence[MatchingSideScope] = (),
    ) -> frozenset[str]: ...


def identity_scope(device: Device, side: MatchSide) -> MatchingSideScope:
    """Track-area identity scope used by discovery and translation."""
    return MatchingSideScope(
        device_id=device.device_id,
        kind=device.kind,
        side=side,
        roots=tuple(root.raw for root in track_roots(device)),
        denied=tuple(root.raw for root in non_track_roots(device)),
        excluded=tuple(root.raw for root in device.excluded),
    )


type PlaylistSyncUnitOfWorkFactory = Callable[[], PlaylistSyncReadUnitOfWorkProtocol]


@dataclass(frozen=True, slots=True)
class PlaylistCopy:
    """One sealed current playlist copy with ordered resolved occurrences."""

    device: Device
    location: DeviceLocation
    evidence: FileEvidence
    occurrences: tuple[TrackOccurrence, ...]
    catalog_digests: tuple[str | None, ...]
    audio_facts: tuple[FileEvidence, ...]

    def __post_init__(self) -> None:
        if type(self.device) is not Device:
            raise PlaylistSyncReadError("a playlist copy requires a device descriptor")
        if type(self.location) is not DeviceLocation or self.location.device_id != self.device.device_id:
            raise PlaylistSyncReadError("a playlist copy requires its own device location")
        if type(self.evidence) is not FileEvidence or self.evidence.sha256 is None:
            raise PlaylistSyncReadError("a playlist copy requires sealed facts with a digest")
        object.__setattr__(self, "occurrences", tuple(self.occurrences))
        object.__setattr__(self, "catalog_digests", tuple(self.catalog_digests))
        object.__setattr__(self, "audio_facts", tuple(self.audio_facts))
        if not (len(self.occurrences) == len(self.catalog_digests) == len(self.audio_facts)):
            raise PlaylistSyncReadError("playlist copy evidence must align with its occurrences")
        for occurrence in self.occurrences:
            if type(occurrence) is not TrackOccurrence:
                raise PlaylistSyncReadError("playlist copy occurrences must be TrackOccurrence values")
        for fact in self.audio_facts:
            if type(fact) is not FileEvidence:
                raise PlaylistSyncReadError("playlist copy audio facts must be FileEvidence values")
        for digest in self.catalog_digests:
            if digest is not None and not _is_digest(digest):
                raise PlaylistSyncReadError("catalog digest must be lowercase SHA-256 or None")

    @property
    def identities(self) -> frozenset[str]:
        return frozenset(digest for digest in self.catalog_digests if digest is not None)

    @property
    def identities_complete(self) -> bool:
        return all(digest is not None for digest in self.catalog_digests)


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and len(value) == _DIGEST_HEX and all(char in "0123456789abcdef" for char in value)


def _seconds(value: datetime) -> int:
    return int(value.timestamp())


def _verified_catalog_digest(track: Track, location: DeviceLocation, fact: FileEvidence) -> str | None:
    observation = next((item for item in track.observations if item.location == location), None)
    if observation is None:
        return None
    if observation.size != fact.size or _seconds(observation.modified_at) != _seconds(fact.modified_at):
        return None
    digest = observation.full_hash
    if digest is None:
        return None
    if (
        digest.algorithm != "sha256"
        or digest.version != HASH_ALGORITHM_VERSION
        or digest.prefix_bytes is not None
        or digest.hashed_bytes != fact.size
        or not _is_digest(digest.digest)
    ):
        return None
    return digest.digest


@dataclass(slots=True)
class PlaylistReadBudget:
    max_bytes: int = MAX_VERIFIED_READ_BYTES
    spent: int = 0

    def reserve(self, size: int) -> None:
        if type(size) is not int or size < 0:
            raise PlaylistSyncReadError("invalid playlist read size")
        if self.spent + size > self.max_bytes:
            raise DiscoveryLimitError(f"playlist discovery exceeded {self.max_bytes} verified read bytes")
        self.spent += size


class PlaylistTargetState(StrEnum):
    """Read-only observation of one planned playlist destination."""

    MISSING = "missing"
    OCCUPIED = "occupied"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class PlaylistTargetProbe:
    """A confirmed absence is distinct from an occupied or unknown path."""

    state: PlaylistTargetState
    fact: FileEvidence | None = None


@dataclass(slots=True)
class TranslationContext:
    """Per-run state shared by all cross-device translations."""

    source_entry: DeviceEntry
    destination_entry: DeviceEntry
    source_device: Device
    destination_device: Device
    source_transport: BaseDevice
    destination_transport: BaseDevice
    matching: MatchingService | None = None
    hashing: HashingBudget = field(default_factory=HashingBudget)
    matching_outcome: MatchingOutcome | None = None


class PlaylistSyncReads:
    """Exact reads over playlist bytes, catalog owners and live audio files."""

    def __init__(
        self,
        uow_factory: PlaylistSyncUnitOfWorkFactory,
        reader_factory: PlaylistReaderFactory,
        *,
        evidence_reader: TransportEvidenceReader | None = None,
        max_file_bytes: int = MAX_PLAYLIST_FILE_BYTES,
        max_entries: int = MAX_PLAYLIST_ENTRIES,
    ) -> None:
        if type(max_file_bytes) is not int or max_file_bytes <= 0:
            raise ValueError("max_file_bytes must be a positive integer")
        if type(max_entries) is not int or max_entries <= 0:
            raise ValueError("max_entries must be a positive integer")
        self._uow_factory = uow_factory
        self._reader_factory = reader_factory
        self._evidence = evidence_reader if evidence_reader is not None else TransportEvidenceReader()
        self._max_file_bytes = max_file_bytes
        self._max_entries = max_entries

    async def list_headers(
        self,
        device: Device,
        *,
        limit: int = MAX_HEADERS_PER_SIDE,
    ) -> tuple[PlaylistHeader, ...]:
        """Read paginated M3U8 headers inside the current managed roots."""
        if type(limit) is not int or limit <= 0:
            raise ValueError("header limit must be a positive integer")
        headers: list[PlaylistHeader] = []
        cursor: PlaylistCursor | None = None
        async with self._uow_factory() as uow:
            await uow.begin_read()
            while True:
                page = await uow.playlist_reads.list_page(
                    device_id=device.device_id,
                    limit=min(500, limit),
                    cursor=cursor,
                )
                for header in page.items:
                    if header.device_id != device.device_id:
                        raise PlaylistSyncReadError("playlist header belongs to another device")
                    if header.format is not PlaylistFormat.M3U8:
                        continue
                    try:
                        validate_playlist_location(
                            device,
                            DeviceLocation(device_id=device.device_id, raw_path=header.raw_path),
                        )
                    except DomainError:
                        # Catalog rows can outlive a changed directory_pairs
                        # configuration; they are not discovery candidates.
                        continue
                    headers.append(header)
                    if len(headers) > limit:
                        raise DiscoveryLimitError(f"playlist discovery accepts at most {limit} headers per side")
                if page.next_cursor is None:
                    break
                cursor = page.next_cursor
        return tuple(headers)

    async def get_playlist_header(self, playlist_id: PlaylistId) -> PlaylistHeader | None:
        """Read one imported playlist header by id, or `None` when absent."""
        if type(playlist_id) is not PlaylistId:
            raise ValueError("playlist id must be a PlaylistId")
        async with self._uow_factory() as uow:
            await uow.begin_read()
            details = await uow.playlist_reads.get_details(playlist_id)
        return None if details is None else details.header

    async def probe_playlist_target(
        self,
        entry: DeviceEntry,
        transport: BaseDevice,
        location: DeviceLocation,
    ) -> PlaylistTargetProbe:
        """Distinguish confirmed absence from an occupied or unknown path."""
        device = entry.device
        if device is None:
            return PlaylistTargetProbe(state=PlaylistTargetState.UNKNOWN)
        exists = getattr(transport, "exists", None)
        if callable(exists):
            try:
                found = await exists(location)
            except Exception as exc:
                if "NotAFile" in type(exc).__name__ or "UnsafePath" in type(exc).__name__:
                    return PlaylistTargetProbe(state=PlaylistTargetState.OCCUPIED)
                return PlaylistTargetProbe(state=PlaylistTargetState.UNKNOWN)
            return PlaylistTargetProbe(state=PlaylistTargetState.OCCUPIED if found else PlaylistTargetState.MISSING)
        try:
            evidence = await self._evidence.observe(transport, device, (location,))
        except Exception:
            return PlaylistTargetProbe(state=PlaylistTargetState.UNKNOWN)
        fact = evidence[0]
        if fact is None:
            return PlaylistTargetProbe(state=PlaylistTargetState.MISSING)
        return PlaylistTargetProbe(state=PlaylistTargetState.OCCUPIED, fact=fact)

    async def live_playlist_keys(
        self,
        entry: DeviceEntry,
        transport: BaseDevice,
    ) -> frozenset[tuple[str, str]] | None:
        """Return live playlist-role paths or `None` when listing coverage is incomplete."""
        device = entry.device
        if device is None:
            return None
        try:
            result = await transport.take_snapshot(None)
        except Exception:
            return None
        snapshot = result.snapshot
        if (
            not snapshot.complete
            or result.issues
            or snapshot.device_id != device.device_id
            or snapshot.kind is not device.kind
        ):
            return None
        keys: set[tuple[str, str]] = set()
        for item in snapshot.entries:
            if not item.location.raw_path.lower().endswith(".m3u8"):
                continue
            try:
                validate_playlist_location(device, item.location)
            except DomainError:
                continue
            keys.add((item.location.device_id.value, location_keys(item.location).path_key))
        return frozenset(keys)

    async def observe_audio(
        self,
        device: Device,
        transport: BaseDevice,
        locations: Sequence[DeviceLocation],
    ) -> tuple[FileEvidence | None, ...]:
        """Observe exact live audio facts through the same verified evidence reader."""
        if not locations:
            return ()
        return await self._evidence.observe(transport, device, tuple(locations))

    async def observe_file(
        self,
        device: Device,
        transport: BaseDevice,
        location: DeviceLocation,
    ) -> FileEvidence | None:
        """Observe one exact live file fact for a guarded write."""
        observed = await self._evidence.observe(transport, device, (location,))
        return observed[0]

    async def verify_playlist_fact(
        self,
        fact: FileEvidence,
        device: Device,
        transport: BaseDevice,
        *,
        hashing: HashingBudget | None = None,
    ) -> bool:
        """Require the target playlist to still match its sealed exact facts."""
        current = await self.observe_file(device, transport, fact.location)
        if current is None or current.size != fact.size or _seconds(current.modified_at) != _seconds(fact.modified_at):
            return False
        if fact.sha256 is None:
            return False
        try:
            digest = await full_sha256(
                transport,
                device,
                fact.location,
                size=fact.size,
                modified_at=fact.modified_at,
                budget=hashing if hashing is not None else HashingBudget(),
            )
        except Exception:
            return False
        return digest == fact.sha256

    async def verify_audio_guard(
        self,
        guard: AudioGuard,
        device: Device,
        transport: BaseDevice,
        *,
        hashing: HashingBudget | None = None,
    ) -> bool:
        """Recheck one stored audio route, its catalog owner and optional full hash."""
        fact = guard.fact
        if fact.location.device_id != device.device_id:
            return False
        current = await self.observe_file(device, transport, fact.location)
        if current is None or current.size != fact.size or _seconds(current.modified_at) != _seconds(fact.modified_at):
            return False
        key = (device.device_id, location_keys(fact.location).path_key)
        async with self._uow_factory() as uow:
            await uow.begin_read()
            owners = await self._lookup_owners(uow, (key,))
        track = owners.get((key[0].value, key[1]))
        if track is None or track.is_deleted or track.track_id != guard.track_id:
            return False
        if fact.sha256 is None:
            return True
        try:
            digest = await full_sha256(
                transport,
                device,
                fact.location,
                size=fact.size,
                modified_at=fact.modified_at,
                budget=hashing if hashing is not None else HashingBudget(),
            )
        except Exception:
            return False
        return digest == fact.sha256

    async def read_playlist_bytes(
        self,
        entry: DeviceEntry,
        transport: BaseDevice,
        location: DeviceLocation,
        expected: FilePrecondition,
        *,
        max_bytes: int,
    ) -> bytes:
        """Read exact current playlist bytes through the guarded reader."""
        reader = self._reader_factory(entry, transport)
        try:
            return await reader.read(location, expected, max_bytes=max_bytes)
        finally:
            await reader.aclose()

    async def read_copy(
        self,
        entry: DeviceEntry,
        transport: BaseDevice,
        location: DeviceLocation,
        *,
        budget: PlaylistReadBudget | None = None,
        identity_scopes: Sequence[MatchingSideScope] | None = None,
        suppressed_path_keys: frozenset[tuple[str, str]] = frozenset(),
        projected_copies: CopyProjection | None = None,
    ) -> PlaylistCopy:
        """Read one current playlist copy from its bytes and seal every fact."""
        device = entry.device
        if device is None:
            raise PlaylistSyncReadError("device descriptor is unavailable")
        if transport.device_id != device.device_id:
            raise PlaylistSyncReadError("playlist transport belongs to another device")
        if location.device_id != device.device_id:
            raise PlaylistSyncReadError("playlist location belongs to another device")
        observed = await self._evidence.observe(transport, device, (location,))
        fact = observed[0]
        if fact is None:
            raise PlaylistCopyMissingError(f"playlist is missing: {location.raw_path!r}")
        if fact.size > self._max_file_bytes:
            raise PlaylistSyncReadError(f"playlist exceeds the {self._max_file_bytes}-byte limit")
        reader = self._reader_factory(entry, transport)
        try:
            data = await reader.read(
                location,
                FilePrecondition(size=fact.size, modified_at=fact.modified_at),
                max_bytes=self._max_file_bytes,
            )
        except Exception as exc:
            raise PlaylistCopyChangedError(f"playlist could not be read exactly: {location.raw_path!r}") from exc
        finally:
            await reader.aclose()
        if len(data) != fact.size:
            raise PlaylistCopyChangedError("playlist size changed during reading")
        if budget is not None:
            budget.reserve(len(data))
        digest = hashlib.sha256(data).hexdigest()
        sealed = FileEvidence(location=location, size=fact.size, modified_at=fact.modified_at, sha256=digest)
        try:
            lines = parse_renderable_m3u8(data, max_entries=self._max_entries)
        except DomainError as exc:
            raise PlaylistSyncReadError(f"playlist is not safely rewritable: {location.raw_path!r}") from exc

        projected_by_key = (
            {} if projected_copies is None else {copy.location_key: copy for copy in projected_copies.copies}
        )
        resolved: list[tuple[int, DeviceLocation, str | None, ProjectedCopy | None]] = []
        for line in lines:
            try:
                resolved_location = resolve_playlist_entry(
                    line.location,
                    device=device,
                    playlist_location=location,
                )
            except DomainError as exc:
                raise PlaylistCopyUnresolvedError(
                    f"playlist line cannot be resolved: {line.location!r}",
                    line=line.line_number,
                ) from exc
            key = (resolved_location.device_id.value, location_keys(resolved_location).path_key)
            if key in suppressed_path_keys:
                continue
            resolved.append((line.line_number, resolved_location, line.extinf, projected_by_key.get(key)))

        normal = [item for item in resolved if item[3] is None]
        keys = [(device.device_id, location_keys(item[1]).path_key) for item in normal]
        async with self._uow_factory() as uow:
            await uow.begin_read()
            owners = await self._lookup_owners(uow, keys)
        audio_locations = tuple(item[1] for item in normal)
        audio_evidence = await self._evidence.observe(transport, device, audio_locations)
        occurrences: list[TrackOccurrence] = []
        digests: list[str | None] = []
        facts: list[FileEvidence] = []
        normal_index = 0
        for line_number, audio_location, extinf, projected in resolved:
            if projected is not None:
                occurrences.append(
                    TrackOccurrence(
                        location=audio_location,
                        track_id=projected.track_id,
                        line=line_number,
                        extinf=extinf,
                    )
                )
                digests.append(projected.expected_sha256)
                facts.append(
                    FileEvidence(
                        location=audio_location,
                        size=projected.expected_size,
                        modified_at=projected.expected_modified_at,
                        sha256=projected.expected_sha256,
                    )
                )
                continue
            normal_key = keys[normal_index]
            track = owners.get((normal_key[0].value, normal_key[1]))
            if track is None:
                raise PlaylistCopyUnresolvedError(
                    f"playlist line has no catalog owner: {audio_location.raw_path!r}",
                    line=line_number,
                )
            if track.is_deleted:
                raise PlaylistCopyUnresolvedError(
                    f"playlist line references a soft-deleted track: {audio_location.raw_path!r}",
                    line=line_number,
                )
            audio_fact = audio_evidence[normal_index]
            normal_index += 1
            if audio_fact is None:
                raise PlaylistCopyUnresolvedError(
                    f"playlist line has no live audio file: {audio_location.raw_path!r}",
                    line=line_number,
                )
            occurrences.append(
                TrackOccurrence(
                    location=audio_location,
                    track_id=track.track_id,
                    line=line_number,
                    extinf=extinf,
                )
            )
            digests.append(_verified_catalog_digest(track, audio_location, audio_fact))
            facts.append(audio_fact)
        unique_digests = await self._unique_catalog_digests(
            tuple(digest for digest in digests if digest is not None),
            identity_scopes if identity_scopes is not None else (identity_scope(device, MatchSide.LOCAL),),
        )
        resolved_digests = tuple(
            digest if digest is not None and digest in unique_digests else None for digest in digests
        )
        return PlaylistCopy(
            device=device,
            location=location,
            evidence=sealed,
            occurrences=tuple(occurrences),
            catalog_digests=resolved_digests,
            audio_facts=tuple(facts),
        )

    async def _unique_catalog_digests(
        self,
        digests: Sequence[str],
        scopes: Sequence[MatchingSideScope],
    ) -> frozenset[str]:
        """Require a shared full digest to identify exactly one catalog track in scope."""
        if not digests:
            return frozenset()
        async with self._uow_factory() as uow:
            await uow.begin_read()
            return await uow.catalog.lookup_unique_full_digests(
                tuple(sorted(set(digests))),
                scopes=tuple(scopes),
            )

    @staticmethod
    async def _lookup_owners(
        uow: PlaylistSyncReadUnitOfWorkProtocol,
        keys: Sequence[tuple[DeviceId, str]],
    ) -> Mapping[tuple[str, str], Track]:
        owners: dict[tuple[str, str], Track] = {}
        for start in range(0, len(keys), CATALOG_LOOKUP_CHUNK):
            chunk = tuple(keys[start : start + CATALOG_LOOKUP_CHUNK])
            found = await uow.catalog.lookup_locations(chunk)
            for key, track in found.items():
                owners[key] = track
        return owners

    async def translate_occurrence(
        self,
        occurrence: TrackOccurrence,
        context: TranslationContext,
        *,
        source_digest: str | None,
    ) -> TrackOccurrence:
        """Translate one occurrence to the destination device with verified content."""
        if occurrence.location.device_id != context.source_device.device_id:
            raise PlaylistTranslationError("occurrence belongs to another source device", code="track_missing")
        canonical = to_canonical(occurrence.location, context.source_device)
        if canonical is not None:
            exact = await self._exact_route(occurrence, canonical, context, source_digest)
            if exact is not None:
                return exact
        return await self._matching_route(occurrence, context, source_digest)

    async def _exact_route(
        self,
        occurrence: TrackOccurrence,
        canonical: CanonicalPath,
        context: TranslationContext,
        source_digest: str | None,
    ) -> TrackOccurrence | None:
        candidates: list[DeviceLocation] = []
        for root in context.destination_device.roots:
            if root.slot != canonical.slot or RootRole.TRACKS not in root.roles:
                continue
            try:
                candidates.append(location_in_root(canonical, context.destination_device, root))
            except DomainError:
                continue
        if not candidates:
            return None
        evidence = await self._evidence.observe(
            context.destination_transport, context.destination_device, tuple(candidates)
        )
        present = tuple(
            (candidate, fact) for candidate, fact in zip(candidates, evidence, strict=True) if fact is not None
        )
        if not present:
            return None
        keys = [(context.destination_device.device_id, location_keys(item[0]).path_key) for item in present]
        async with self._uow_factory() as uow:
            await uow.begin_read()
            owners = await self._lookup_owners(uow, keys)
        viable: list[tuple[DeviceLocation, FileEvidence, Track, str | None]] = []
        for (candidate, fact), key in zip(present, keys, strict=True):
            track = owners.get((key[0].value, key[1]))
            if track is None or track.is_deleted:
                continue
            digest = _verified_catalog_digest(track, candidate, fact)
            if source_digest is not None and digest is not None and source_digest != digest:
                continue
            viable.append((candidate, fact, track, digest))
        if not viable:
            return None
        if len(viable) > 1:
            digests = {item[3] for item in viable}
            if None in digests or len(digests) != 1:
                raise PlaylistTranslationError(
                    f"multiple destination copies without identical verified content: {occurrence.location.raw_path!r}",
                    code="track_ambiguous",
                )
            target_location: DeviceLocation | None = None
            target_root = context.destination_device.target_root
            if target_root is not None and RootRole.TRACKS in target_root.roles:
                try:
                    target_location = location_in_root(
                        canonical,
                        context.destination_device,
                        target_root,
                    )
                except DomainError:
                    target_location = None
            target = next(
                (item for item in viable if target_location is not None and item[0] == target_location),
                viable[0],
            )
            viable = [target]
        candidate, _fact, track, _digest = viable[0]
        return TrackOccurrence(
            location=candidate,
            track_id=track.track_id,
            line=occurrence.line,
            extinf=occurrence.extinf,
        )

    async def _matching_route(
        self,
        occurrence: TrackOccurrence,
        context: TranslationContext,
        source_digest: str | None,
    ) -> TrackOccurrence:
        matching = context.matching
        if matching is None:
            raise PlaylistTranslationError(
                f"no exact destination route for {occurrence.location.raw_path!r}",
                code="track_missing",
            )
        outcome = context.matching_outcome
        if outcome is None:
            preparation = matching.prepare(context.source_entry, context.destination_entry, None)
            outcome = await matching.execute(
                preparation,
                task_id=TaskId("playlist-sync-translation"),
                on_progress=lambda _progress: None,
                is_stopping=lambda: False,
            )
            context.matching_outcome = outcome
        candidates = [candidate for candidate in outcome.accepted if candidate.local_track_id == occurrence.track_id]
        if not candidates:
            raise PlaylistTranslationError(
                f"no accepted matching candidate for {occurrence.location.raw_path!r}",
                code="track_missing",
            )
        best = max(candidate.weighted_score for candidate in candidates)
        top = [candidate for candidate in candidates if candidate.weighted_score == best]
        if len(top) != 1:
            raise PlaylistTranslationError(
                f"multiple matching candidates at the same precedence: {occurrence.location.raw_path!r}",
                code="track_ambiguous",
            )
        destination_track_id = top[0].remote_track_id
        async with self._uow_factory() as uow:
            await uow.begin_read()
            tracks = await uow.tracks.find(TrackQuery(filters=(TrackIdFilter(destination_track_id),)))
        destination_track = next(
            (track for track in tracks.tracks if track.track_id == destination_track_id),
            None,
        )
        if destination_track is None or destination_track.is_deleted or destination_track.locations is None:
            raise PlaylistTranslationError(
                f"matching candidate has no catalogued destination: {occurrence.location.raw_path!r}",
                code="track_missing",
            )
        destinations = tuple(
            location
            for location in destination_track.locations
            if location.device_id == context.destination_device.device_id
            and RootRole.TRACKS in roles_for_path(context.destination_device, location.raw_path)
        )
        if not destinations:
            raise PlaylistTranslationError(
                f"matching candidate has no destination location: {occurrence.location.raw_path!r}",
                code="track_missing",
            )
        facts = await self._evidence.observe(context.destination_transport, context.destination_device, destinations)
        present = tuple(
            (location, fact) for location, fact in zip(destinations, facts, strict=True) if fact is not None
        )
        if len(present) != 1:
            raise PlaylistTranslationError(
                f"matching candidate has no single live destination: {occurrence.location.raw_path!r}",
                code="track_ambiguous",
            )
        destination, destination_fact = present[0]
        source_fact = (
            await self._evidence.observe(context.source_transport, context.source_device, (occurrence.location,))
        )[0]
        if source_fact is None:
            raise PlaylistTranslationError(
                f"source audio disappeared: {occurrence.location.raw_path!r}",
                code="track_missing",
            )
        try:
            source_hash = await full_sha256(
                context.source_transport,
                context.source_device,
                occurrence.location,
                size=source_fact.size,
                modified_at=source_fact.modified_at,
                budget=context.hashing,
            )
            destination_hash = await full_sha256(
                context.destination_transport,
                context.destination_device,
                destination,
                size=destination_fact.size,
                modified_at=destination_fact.modified_at,
                budget=context.hashing,
            )
        except Exception as exc:
            raise PlaylistTranslationError(
                f"content verification failed for {occurrence.location.raw_path!r}",
                code="track_ambiguous",
            ) from exc
        if source_hash != destination_hash:
            raise PlaylistTranslationError(
                f"matching candidate content differs: {occurrence.location.raw_path!r}",
                code="track_ambiguous",
            )
        if source_digest is not None and source_digest != source_hash:
            raise PlaylistTranslationError(
                f"catalog digest differs from the source bytes: {occurrence.location.raw_path!r}",
                code="track_ambiguous",
            )
        return TrackOccurrence(
            location=destination,
            track_id=destination_track.track_id,
            line=occurrence.line,
            extinf=occurrence.extinf,
        )


__all__ = [
    "CATALOG_LOOKUP_CHUNK",
    "MAX_PLAYLIST_ENTRIES",
    "MAX_PLAYLIST_FILE_BYTES",
    "PlaylistCopy",
    "PlaylistCopyChangedError",
    "PlaylistCopyMissingError",
    "PlaylistCopyUnresolvedError",
    "PlaylistReadBudget",
    "PlaylistReadRepository",
    "PlaylistSyncReadError",
    "PlaylistSyncReadUnitOfWorkProtocol",
    "PlaylistSyncReads",
    "PlaylistTargetProbe",
    "PlaylistTargetState",
    "PlaylistTranslationError",
    "TranslationContext",
]
