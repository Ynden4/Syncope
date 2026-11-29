"""Shared harness for playlist sync unit tests (no real devices)."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from factories.application import make_entry
from factories.paths import make_location
from syncope.application.dto.playlists import PlaylistHeader, PlaylistPage
from syncope.application.playlists.sync.reads import PlaylistReadBudget, PlaylistSyncReads
from syncope.domain.devices.models import Device, DeviceId, DeviceKind
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.playlists.models import PlaylistFormat, PlaylistId
from syncope.domain.snapshots.models import (
    DeviceSnapshot,
    SnapshotResult,
    SnapshotScopeKind,
    TrackSnapshot,
)
from syncope.domain.tracks.filters import TrackIdFilter
from syncope.domain.tracks.models import (
    FileHash,
    Track,
    TrackDuration,
    TrackId,
    TrackList,
    TrackLocationObservation,
    TrackTags,
)

NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_track(
    device: str,
    path: str,
    data: bytes,
    *,
    track_id: str,
    digest_value: str | None = None,
    deleted: bool = False,
    with_hash: bool = True,
) -> Track:
    location = make_location(device, path)
    full_hash = (
        FileHash(digest=digest_value or sha(data), hashed_bytes=len(data), prefix_bytes=None) if with_hash else None
    )
    observation = TrackLocationObservation(
        location=location,
        size=len(data),
        modified_at=NOW,
        last_observed_at=NOW,
        source_task_id="test",
        full_hash=full_hash,
    )
    return Track(
        filename=Path(path).name,
        duration=TrackDuration(1),
        tags=TrackTags(),
        locations=frozenset({location}),
        track_id=TrackId(track_id),
        is_deleted=deleted,
        observations=(observation,),
    )


def owners_for(*tracks: Track) -> dict[tuple[str, str], Track]:
    owners: dict[tuple[str, str], Track] = {}
    for track in tracks:
        for location in track.locations or frozenset():
            owners[(location.device_id.value, location_keys(location).path_key)] = track
    return owners


def header(device: str, raw_path: str, name: str, *, playlist_id: str = "playlist-1") -> PlaylistHeader:
    return PlaylistHeader(
        playlist_id=PlaylistId(playlist_id),
        device_id=DeviceId(device),
        name=name,
        filename=Path(raw_path).name,
        format=PlaylistFormat.M3U8,
        raw_path=raw_path,
        relative_path=name + ".m3u8",
        track_count=1,
    )


class FakeTransport:
    def __init__(self, device: Device, files: dict[str, tuple[bytes, datetime]]) -> None:
        self._device = device
        self.files = dict(files)
        self.observed: list[tuple[str, ...]] = []
        self.read_slices: list[tuple[str, int, int]] = []
        self.fail_slice = False

    @property
    def device_id(self) -> DeviceId:
        return self._device.device_id

    async def take_snapshot_for(self, locations) -> SnapshotResult:
        unique: list[DeviceLocation] = []
        seen: set[str] = set()
        for location in locations:
            if location.raw_path in seen:
                continue
            seen.add(location.raw_path)
            unique.append(location)
        requested = tuple(unique)
        self.observed.append(tuple(location.raw_path for location in requested))
        entries = tuple(
            TrackSnapshot(
                location=location,
                size=len(self.files[location.raw_path][0]),
                modified_at=self.files[location.raw_path][1],
            )
            for location in requested
            if location.raw_path in self.files
        )
        snapshot = DeviceSnapshot(
            device_id=self._device.device_id,
            taken_at=NOW,
            entries=entries,
            kind=self._device.kind,
            scope=tuple(location.raw_path for location in requested),
            scope_kind=SnapshotScopeKind.LOCATIONS,
            complete=True,
        )
        return SnapshotResult(snapshot=snapshot)

    async def read_slice(self, location: DeviceLocation, offset: int, size: int) -> bytes:
        if self.fail_slice:
            raise RuntimeError("unsupported slice")
        self.read_slices.append((location.raw_path, offset, size))
        return self.files[location.raw_path][0][offset : offset + size]


class FakeReader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.closed = False

    async def read(self, location, expected: FilePrecondition, *, max_bytes: int) -> bytes:
        del location, expected, max_bytes
        return self.data

    async def aclose(self) -> None:
        self.closed = True


class FakePlaylistRepo:
    def __init__(self, headers: Sequence[PlaylistHeader], details: dict[str, PlaylistHeader] | None = None) -> None:
        self.headers = tuple(headers)
        self.details = dict(details or {})
        self.pages = 0

    async def list_page(self, *, device_id, limit: int, cursor) -> PlaylistPage:
        del limit, cursor
        self.pages += 1
        return PlaylistPage(
            items=tuple(header for header in self.headers if header.device_id == device_id),
            next_cursor=None,
        )

    async def get_details(self, playlist_id: PlaylistId):
        from syncope.application.dto.playlists import PlaylistDetails

        found = self.details.get(playlist_id.value)
        return None if found is None else PlaylistDetails(header=found, entries=())


class FakeCatalog:
    def __init__(self, owners: dict[tuple[str, str], Track]) -> None:
        self.owners = owners
        self.calls: list[tuple[tuple[str, str], ...]] = []
        self.unique_digests: frozenset[str] | None = None

    async def lookup_locations(self, keys: Sequence[tuple[DeviceId, str]]):
        requested = tuple((device_id.value, path_key) for device_id, path_key in keys)
        self.calls.append(requested)
        return {key: self.owners[key] for key in requested if key in self.owners}

    async def lookup_unique_full_digests(self, digests: Sequence[str], *, scopes=()):
        known = {digest for track in self.owners.values() for digest in _observed_digests(track)}
        if self.unique_digests is not None:
            return frozenset(set(digests) & self.unique_digests)
        return frozenset(set(digests) & known)


def _observed_digests(track: Track) -> set[str]:
    result: set[str] = set()
    for observation in track.observations:
        digest = observation.full_hash
        if digest is not None and digest.algorithm == "sha256" and digest.prefix_bytes is None:
            result.add(digest.digest)
    return result


class FakeTracks:
    def __init__(self, tracks: Sequence[Track] = ()) -> None:
        self.items = tuple(tracks)

    async def find(self, query) -> TrackList:
        ids = {item.track_id for item in query.filters if isinstance(item, TrackIdFilter)}
        return TrackList(tracks=[track for track in self.items if not ids or track.track_id in ids])


class FakeUoW:
    def __init__(
        self,
        *,
        headers: Sequence[PlaylistHeader] = (),
        details: dict[str, PlaylistHeader] | None = None,
        owners: dict[tuple[str, str], Track] | None = None,
        tracks: Sequence[Track] = (),
    ) -> None:
        self.playlist_reads = FakePlaylistRepo(headers, details)
        self.catalog = FakeCatalog(owners or {})
        self.tracks = FakeTracks(tracks)
        self.begun = 0

    async def __aenter__(self) -> FakeUoW:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def begin_read(self) -> None:
        self.begun += 1

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


@dataclass
class PlaylistSides:
    """Two devices with playlist bytes, audio bytes and catalog owners."""

    pc_entry: object
    phone_entry: object
    pc_transport: FakeTransport
    phone_transport: FakeTransport
    uow: FakeUoW
    readers: dict[str, FakeReader] = field(default_factory=dict)
    reads: PlaylistSyncReads | None = None

    def __post_init__(self) -> None:
        readers = self.readers

        def reader_factory(entry, transport):
            return readers[entry.device_id.value]

        self.reads = PlaylistSyncReads(lambda: self.uow, reader_factory)


def build_sides(
    *,
    pc_playlist: bytes,
    phone_playlist: bytes,
    pc_audio: dict[str, bytes] | None = None,
    phone_audio: dict[str, bytes] | None = None,
    pc_playlist_path: str = r"C:\Music\Playlists\Mix.m3u8",
    phone_playlist_path: str = "/storage/emulated/0/Music/Playlists/Mix.m3u8",
    headers: Sequence[PlaylistHeader] = (),
    details: dict[str, PlaylistHeader] | None = None,
    extra_tracks: Sequence[Track] = (),
    pc_tracks: Sequence[Track] = (),
    phone_tracks: Sequence[Track] = (),
) -> PlaylistSides:
    pc_entry = make_entry("pc")
    phone_entry = make_entry("phone", kind=DeviceKind.ANDROID)

    pc_files: dict[str, tuple[bytes, datetime]] = {}
    phone_files: dict[str, tuple[bytes, datetime]] = {}
    for path, data in (pc_audio or {}).items():
        pc_files[path] = (data, NOW)
    for path, data in (phone_audio or {}).items():
        phone_files[path] = (data, NOW)
    pc_owned = tuple(pc_tracks)
    phone_owned = tuple(phone_tracks)
    pc_files[pc_playlist_path] = (pc_playlist, NOW)
    phone_files[phone_playlist_path] = (phone_playlist, NOW)
    pc_transport = FakeTransport(pc_entry.device, pc_files)
    phone_transport = FakeTransport(phone_entry.device, phone_files)
    all_tracks = (*pc_owned, *phone_owned, *extra_tracks)
    uow = FakeUoW(headers=headers, details=details, owners=owners_for(*all_tracks), tracks=all_tracks)
    readers = {"pc": FakeReader(pc_playlist), "phone": FakeReader(phone_playlist)}
    return PlaylistSides(
        pc_entry=pc_entry,
        phone_entry=phone_entry,
        pc_transport=pc_transport,
        phone_transport=phone_transport,
        uow=uow,
        readers=readers,
    )


__all__ = [
    "NOW",
    "FakeCatalog",
    "FakePlaylistRepo",
    "FakeReader",
    "FakeTracks",
    "FakeTransport",
    "FakeUoW",
    "PlaylistReadBudget",
    "PlaylistSides",
    "build_sides",
    "header",
    "make_track",
    "owners_for",
    "sha",
]
