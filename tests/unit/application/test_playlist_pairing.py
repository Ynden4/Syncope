"""Verified playlist reads, discovery orchestration and translation tests."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

from factories.application import FakeProvider, FakeRegistry, make_entry
from factories.paths import make_location
from syncope.application.dto.playlists import PlaylistHeader, PlaylistPage
from syncope.application.playlists.sync.errors import (
    PlaylistCopyChangedError,
    PlaylistCopyUnresolvedError,
    PlaylistDiscoveryError,
    PlaylistTranslationError,
)
from syncope.application.playlists.sync.models import TrackOccurrence
from syncope.application.playlists.sync.pairing import DiscoveryReport, PlaylistPairDiscovery
from syncope.application.playlists.sync.reads import PlaylistSyncReads, TranslationContext
from syncope.application.settings.pairs import PlaylistPairs
from syncope.config.converters import to_playlist_pairs
from syncope.config.errors import ConfigConflictError
from syncope.config.pair_adapters import ConfigPlaylistPairStore
from syncope.config.pairs import PlaylistPairsConfig, PlaylistPairSource
from syncope.config.pairs_store import PlaylistPairStore
from syncope.domain.devices.models import DeviceId, DeviceKind, DeviceRoot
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
PC_PLAYLIST = r"C:\Music\Playlists\Road Trip.m3u8"
PHONE_PLAYLIST = "/storage/emulated/0/Music/Playlists/Road Trip.m3u8"
PC_AUDIO = r"C:\Music\A.flac"
PHONE_AUDIO = "/storage/emulated/0/Music/A.flac"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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
        FileHash(digest=digest_value or digest(data), hashed_bytes=len(data), prefix_bytes=None) if with_hash else None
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


class FakeTransport:
    def __init__(self, device, files: dict[str, tuple[bytes, datetime]]) -> None:
        self._device = device
        self.files = files
        self.observed: list[tuple[str, ...]] = []
        self.read_slices: list[tuple[str, int, int]] = []
        self.snapshot_complete = True

    @property
    def device_id(self) -> DeviceId:
        return self._device.device_id

    async def take_snapshot_for(self, locations) -> SnapshotResult:
        requested = tuple(locations)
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
        self.read_slices.append((location.raw_path, offset, size))
        return self.files[location.raw_path][0][offset : offset + size]

    async def take_snapshot(self, scope) -> SnapshotResult:
        del scope
        entries = tuple(
            TrackSnapshot(
                location=make_location(self._device.device_id.value, raw_path),
                size=len(data),
                modified_at=mtime,
            )
            for raw_path, (data, mtime) in self.files.items()
        )
        snapshot = DeviceSnapshot(
            device_id=self._device.device_id,
            taken_at=NOW,
            entries=entries,
            kind=self._device.kind,
            scope=tuple(root.raw for root in self._device.roots),
            scope_kind=SnapshotScopeKind.LIBRARY,
            complete=self.snapshot_complete,
        )
        return SnapshotResult(snapshot=snapshot)


class FakeReader:
    def __init__(self, data: bytes, *, length_override: int | None = None) -> None:
        self.data = data
        self.length_override = length_override
        self.closed = False

    async def read(self, location, expected: FilePrecondition, *, max_bytes: int) -> bytes:
        del location, expected, max_bytes
        if self.length_override is not None:
            return b"x" * self.length_override
        return self.data

    async def aclose(self) -> None:
        self.closed = True


class FakePlaylistRepo:
    def __init__(self, headers: tuple[PlaylistHeader, ...]) -> None:
        self.headers = headers

    async def list_page(self, *, device_id, limit: int, cursor) -> PlaylistPage:
        del limit, cursor
        return PlaylistPage(
            items=tuple(header for header in self.headers if header.device_id == device_id),
            next_cursor=None,
        )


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
        if self.unique_digests is not None:
            return frozenset(set(digests) & self.unique_digests)
        return frozenset(set(digests) & _observed_digests(self.owners.values()))


def _observed_digests(tracks: Sequence[Track]) -> set[str]:
    result: set[str] = set()
    for track in tracks:
        for observation in track.observations:
            digest = observation.full_hash
            if digest is not None and digest.algorithm == "sha256" and digest.prefix_bytes is None:
                result.add(digest.digest)
    return result


class FakeTracks:
    def __init__(self, tracks: tuple[Track, ...] = ()) -> None:
        self.items = tracks

    async def find(self, query) -> TrackList:
        ids = {item.track_id for item in query.filters if isinstance(item, TrackIdFilter)}
        return TrackList(tracks=[track for track in self.items if not ids or track.track_id in ids])


class FakeUoW:
    def __init__(
        self,
        *,
        headers: tuple[PlaylistHeader, ...] = (),
        owners: dict[tuple[str, str], Track] | None = None,
        tracks: tuple[Track, ...] = (),
    ) -> None:
        self.playlist_reads = FakePlaylistRepo(headers)
        self.catalog = FakeCatalog(owners or {})
        self.tracks = FakeTracks(tracks)
        self.begun = 0
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def begin_read(self) -> None:
        self.begun += 1

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None


class FakeStore:
    def __init__(self, snapshot: PlaylistPairs, *, conflict: bool = False) -> None:
        self.snapshot = snapshot
        self.conflict = conflict
        self.loads = 0
        self.merges = 0
        self.rows = ()
        self.complete: bool | None = None

    async def load_or_empty(self) -> PlaylistPairs:
        self.loads += 1
        return self.snapshot

    async def merge_auto(self, detected, *, complete: bool = True) -> PlaylistPairs:
        self.merges += 1
        self.rows = tuple(detected)
        self.complete = complete
        if self.conflict:
            raise ConfigConflictError("pair file changed")
        return self.snapshot


def owners_for(*tracks: Track) -> dict[tuple[str, str], Track]:
    owners: dict[tuple[str, str], Track] = {}
    for track in tracks:
        location = next(iter(track.locations))
        owners[(location.device_id.value, location_keys(location).path_key)] = track
    return owners


def make_reads(
    *,
    headers: tuple[PlaylistHeader, ...] = (),
    owners: dict[tuple[str, str], Track] | None = None,
    tracks: tuple[Track, ...] = (),
    reader_data: bytes = b"#EXTM3U\n",
    reader_length_override: int | None = None,
) -> tuple[PlaylistSyncReads, FakeUoW, FakeReader]:
    uow = FakeUoW(headers=headers, owners=owners, tracks=tracks)
    reader = FakeReader(reader_data, length_override=reader_length_override)
    reads = PlaylistSyncReads(
        lambda: uow,
        lambda entry, transport: reader,
        max_file_bytes=4 * 1024 * 1024,
        max_entries=50_000,
    )
    return reads, uow, reader


def setup_discovery(
    *,
    save_store: FakeStore | None = None,
    pc_playlist: bytes = b"#EXTM3U\nC:\\Music\\A.flac\n",
    phone_playlist: bytes = b"#EXTM3U\n/storage/emulated/0/Music/A.flac\n",
    pc_name: str = "Road Trip",
    phone_name: str = "Road-Trip",
    pc_track: Track | None = None,
    phone_track: Track | None = None,
) -> tuple[PlaylistPairDiscovery, FakeProvider, FakeTransport, FakeTransport, FakeStore, FakeUoW]:
    pc_entry = make_entry("pc")
    phone_entry = make_entry("phone", kind=DeviceKind.ANDROID)
    pc_transport = FakeTransport(
        pc_entry.device,
        {
            PC_PLAYLIST: (pc_playlist, NOW),
            PC_AUDIO: (b"audio", NOW),
        },
    )
    phone_transport = FakeTransport(
        phone_entry.device,
        {
            PHONE_PLAYLIST: (phone_playlist, NOW),
            PHONE_AUDIO: (b"audio", NOW),
        },
    )
    provider = FakeProvider()
    provider.devices["pc"] = pc_transport
    provider.devices["phone"] = phone_transport
    registry = FakeRegistry(pc_entry, phone_entry)
    pc_track = pc_track or make_track("pc", PC_AUDIO, b"audio", track_id="pc-track")
    phone_track = phone_track or make_track("phone", PHONE_AUDIO, b"audio", track_id="phone-track")
    owners = owners_for(pc_track, phone_track)
    uow = FakeUoW(
        headers=(
            header("pc", PC_PLAYLIST, pc_name),
            header("phone", PHONE_PLAYLIST, phone_name),
        ),
        owners=owners,
        tracks=(pc_track, phone_track),
    )
    reader = FakeReader(pc_playlist)

    def reader_factory(entry, transport):
        if transport is phone_transport:
            return FakeReader(phone_playlist)
        return reader

    reads = PlaylistSyncReads(lambda: uow, reader_factory)
    store = save_store or FakeStore(PlaylistPairs(schema_version=1, pairs=()))
    discovery = PlaylistPairDiscovery(reads, registry, provider, store)
    return discovery, provider, pc_transport, phone_transport, store, uow


def test_read_copy_uses_bytes_not_the_imported_entry_subset() -> None:
    pc_track = make_track("pc", PC_AUDIO, b"audio", track_id="pc-track")
    reads, uow, _reader = make_reads(
        owners=owners_for(pc_track),
        reader_data=b"#EXTM3U\n#EXTINF:1,Title\nC:\\Music\\A.flac\n",
    )
    entry = make_entry("pc")
    transport = FakeTransport(
        entry.device,
        {
            PC_PLAYLIST: (b"#EXTM3U\n#EXTINF:1,Title\nC:\\Music\\A.flac\n", NOW),
            PC_AUDIO: (b"audio", NOW),
        },
    )
    copy = asyncio.run(reads.read_copy(entry, transport, make_location("pc", PC_PLAYLIST)))
    assert [occurrence.location.raw_path for occurrence in copy.occurrences] == [PC_AUDIO]
    assert copy.occurrences[0].extinf == "#EXTINF:1,Title"
    assert copy.evidence.sha256 == digest(b"#EXTM3U\n#EXTINF:1,Title\nC:\\Music\\A.flac\n")
    assert uow.catalog.calls


def test_read_copy_blocks_a_skipped_entry() -> None:
    reads, _uow, _reader = make_reads(owners={}, reader_data=b"#EXTM3U\nC:\\Music\\A.flac\n")
    entry = make_entry("pc")
    transport = FakeTransport(
        entry.device, {PC_PLAYLIST: (b"#EXTM3U\nC:\\Music\\A.flac\n", NOW), PC_AUDIO: (b"audio", NOW)}
    )
    with pytest.raises(PlaylistCopyUnresolvedError) as caught:
        asyncio.run(reads.read_copy(entry, transport, make_location("pc", PC_PLAYLIST)))
    assert caught.value.line == 2


def test_read_copy_detects_size_drift() -> None:
    reads, _uow, _reader = make_reads(reader_length_override=1)
    entry = make_entry("pc")
    transport = FakeTransport(entry.device, {PC_PLAYLIST: (b"#EXTM3U\nC:\\Music\\A.flac\n", NOW)})
    with pytest.raises(PlaylistCopyChangedError):
        asyncio.run(reads.read_copy(entry, transport, make_location("pc", PC_PLAYLIST)))


def test_discovery_dry_run_writes_nothing_and_reports_eligible() -> None:
    discovery, _provider, _pc, _phone, store, _uow = setup_discovery()
    report = asyncio.run(discovery.discover(DeviceId("pc"), DeviceId("phone"), save=False))
    assert isinstance(report, DiscoveryReport)
    assert [proposal.status for proposal in report.proposals] == ["eligible"]
    assert report.saved_count == 0
    assert store.merges == 0


def test_discovery_ignores_headers_outside_current_roots() -> None:
    discovery, _provider, _pc, _phone, store, uow = setup_discovery()
    uow.playlist_reads.headers = (
        header("pc", r"C:\Users\Lenovo\Music\Playlists\sayooshi.m3u8", "sayooshi"),
        header("phone", "/storage/emulated/0/Music/Playlists/sayooshi.m3u8", "sayooshi"),
    )
    report = asyncio.run(discovery.discover(DeviceId("pc"), DeviceId("phone"), save=True))
    assert report.proposals == ()
    assert report.saved_count == 0
    assert store.merges == 0


def test_discovery_save_accepts_unverified_only_when_explicitly_confirmed() -> None:
    discovery, _provider, pc_transport, _phone, store, _uow = setup_discovery()
    del pc_transport.files[PC_PLAYLIST]
    refused = asyncio.run(discovery.discover(DeviceId("pc"), DeviceId("phone"), save=True))
    assert refused.saved_count == 0
    assert store.merges == 0
    report = asyncio.run(
        discovery.discover(
            DeviceId("pc"),
            DeviceId("phone"),
            save=True,
            accept_unverified=True,
        )
    )
    assert [proposal.status for proposal in report.proposals] == ["unverified"]
    assert report.saved_count == 1
    assert store.merges == 1
    assert len(store.rows) == 1


def test_discovery_save_appends_one_eligible_auto_row() -> None:
    discovery, _provider, _pc, _phone, store, _uow = setup_discovery()
    report = asyncio.run(discovery.discover(DeviceId("pc"), DeviceId("phone"), save=True))
    assert report.saved_count == 1
    assert store.merges == 1
    assert store.complete is False
    assert len(store.rows) == 1
    row = store.rows[0]
    assert row.source is PlaylistPairSource.AUTO
    assert row.master is None
    assert row.enabled is True
    assert row.name == "Road Trip"
    assert set(row.refs) == {"pc", "phone"}
    assert row.refs["pc"].path == PC_PLAYLIST
    assert row.refs["phone"].path == PHONE_PLAYLIST


def test_discovery_save_preserves_manual_and_disabled_rows(tmp_path) -> None:
    pair_file = tmp_path / "playlist_pairs.yaml"
    pair_file.write_text(
        "\n".join(
            [
                "schema_version: 1",
                "pairs:",
                "  - id: manual-1",
                "    name: Manual",
                "    source: manual",
                "    confidence: null",
                "    matched_by: manual",
                "    master: pc",
                "    enabled: true",
                "    refs:",
                "      pc: {playlist_id: null, path: 'C:\\\\Music\\\\Playlists\\\\Manual.m3u8', name: Manual}",
                "      phone: {playlist_id: null, path: /storage/emulated/0/Music/Playlists/Manual.m3u8, name: Manual}",
                "  - id: auto-disabled",
                "    name: Disabled",
                "    source: auto",
                "    confidence: 0.9",
                "    matched_by: name",
                "    master: null",
                "    enabled: false",
                "    refs:",
                "      pc: {playlist_id: null, path: 'C:\\\\Music\\\\Playlists\\\\Disabled.m3u8', name: Disabled}",
                "      phone: {playlist_id: null, path: /storage/emulated/0/Music/Playlists/Disabled.m3u8, name: Disabled}",
            ]
        ),
        encoding="utf-8",
    )
    store = PlaylistPairStore(pair_file)
    discovery, _provider, _pc, _phone, _store, _uow = setup_discovery(save_store=ConfigPlaylistPairStore(store))
    report = asyncio.run(discovery.discover(DeviceId("pc"), DeviceId("phone"), save=True))
    assert report.saved_count == 1
    loaded = asyncio.run(store.load())
    ids = {pair.id for pair in loaded.pairs}
    assert "manual-1" in ids
    assert "auto-disabled" in ids
    assert len(ids) == 3
    manual = next(pair for pair in loaded.pairs if pair.id == "manual-1")
    assert manual.master == "pc"
    assert manual.source is PlaylistPairSource.MANUAL
    disabled = next(pair for pair in loaded.pairs if pair.id == "auto-disabled")
    assert disabled.enabled is False


def test_discovery_save_conflict_is_not_retried() -> None:
    store = FakeStore(PlaylistPairs(schema_version=1, pairs=()), conflict=True)
    discovery, _provider, _pc, _phone, _store, _uow = setup_discovery(save_store=store)
    with pytest.raises(ConfigConflictError):
        asyncio.run(discovery.discover(DeviceId("pc"), DeviceId("phone"), save=True))
    assert store.merges == 1


def test_discovery_reserves_alias_equivalent_existing_sides() -> None:
    snapshot = to_playlist_pairs(
        PlaylistPairsConfig.model_validate(
            {
                "schema_version": 1,
                "pairs": [
                    {
                        "id": "manual-1",
                        "name": "Road Trip",
                        "source": "manual",
                        "confidence": None,
                        "matched_by": "manual",
                        "master": "pc",
                        "enabled": True,
                        "refs": {
                            "pc": {"playlist_id": None, "path": PC_PLAYLIST, "name": "Road Trip"},
                            "phone": {
                                "playlist_id": None,
                                "path": "/sdcard/Music/Playlists/Road Trip.m3u8",
                                "name": "Road Trip",
                            },
                        },
                    }
                ],
            }
        )
    )
    discovery, _provider, _pc, _phone, _store, _uow = setup_discovery(save_store=FakeStore(snapshot))
    report = asyncio.run(discovery.discover(DeviceId("pc"), DeviceId("phone"), save=False))
    assert report.proposals == ()


def test_discovery_rejects_same_kind_and_disabled_devices() -> None:
    discovery, _provider, _pc, _phone, _store, _uow = setup_discovery()
    with pytest.raises(PlaylistDiscoveryError):
        asyncio.run(discovery.discover(DeviceId("pc"), DeviceId("pc"), save=False))


def translation_context() -> tuple[TranslationContext, FakeTransport, FakeTransport]:
    pc_entry = make_entry("pc")
    phone_entry = make_entry("phone", kind=DeviceKind.ANDROID)
    pc_transport = FakeTransport(pc_entry.device, {PC_AUDIO: (b"audio", NOW)})
    phone_transport = FakeTransport(phone_entry.device, {PHONE_AUDIO: (b"audio", NOW)})
    context = TranslationContext(
        source_entry=pc_entry,
        destination_entry=phone_entry,
        source_device=pc_entry.device,
        destination_device=phone_entry.device,
        source_transport=pc_transport,
        destination_transport=phone_transport,
    )
    return context, pc_transport, phone_transport


def test_translation_uses_the_exact_canonical_route() -> None:
    context, _pc_transport, _phone_transport = translation_context()
    pc_track = make_track("pc", PC_AUDIO, b"audio", track_id="pc-track")
    phone_track = make_track("phone", PHONE_AUDIO, b"audio", track_id="phone-track")
    reads, _uow, _reader = make_reads(owners=owners_for(pc_track, phone_track))
    occurrence = TrackOccurrence(
        location=make_location("pc", PC_AUDIO),
        track_id=TrackId("pc-track"),
        line=1,
    )
    translated = asyncio.run(reads.translate_occurrence(occurrence, context, source_digest=digest(b"audio")))
    assert translated.location.raw_path == PHONE_AUDIO
    assert translated.track_id == TrackId("phone-track")


def test_translation_blocks_missing_soft_deleted_and_conflicting_routes() -> None:
    context, _pc_transport, phone_transport = translation_context()
    pc_track = make_track("pc", PC_AUDIO, b"audio", track_id="pc-track")
    phone_track = make_track("phone", PHONE_AUDIO, b"audio", track_id="phone-track", deleted=True)
    reads, _uow, _reader = make_reads(owners=owners_for(pc_track, phone_track))
    occurrence = TrackOccurrence(location=make_location("pc", PC_AUDIO), track_id=TrackId("pc-track"), line=1)
    with pytest.raises(PlaylistTranslationError) as deleted:
        asyncio.run(reads.translate_occurrence(occurrence, context, source_digest=digest(b"audio")))
    assert deleted.value.code == "track_missing"

    context, _pc_transport, phone_transport = translation_context()
    phone_transport.files.pop(PHONE_AUDIO)
    with pytest.raises(PlaylistTranslationError) as missing:
        asyncio.run(reads.translate_occurrence(occurrence, context, source_digest=digest(b"audio")))
    assert missing.value.code == "track_missing"

    context, _pc_transport, _phone_transport = translation_context()
    conflicting = make_track(
        "phone",
        PHONE_AUDIO,
        b"other",
        track_id="phone-track",
        digest_value=digest(b"other"),
    )
    reads, _uow, _reader = make_reads(owners=owners_for(pc_track, conflicting))
    with pytest.raises(PlaylistTranslationError) as conflict:
        asyncio.run(reads.translate_occurrence(occurrence, context, source_digest=digest(b"audio")))
    assert conflict.value.code == "track_missing"


def test_translation_chooses_the_target_root_for_identical_mirrors() -> None:
    context, _pc_transport, phone_transport = translation_context()
    second_root = "/storage/emulated/0/Downloads"
    phone_entry = context.destination_entry
    phone_entry = make_entry(
        "phone",
        kind=DeviceKind.ANDROID,
        roots=(
            DeviceRoot(raw="/storage/emulated/0/Music", slot="music"),
            DeviceRoot(raw=second_root, slot="music"),
        ),
    )
    phone_transport._device = phone_entry.device
    phone_transport.files[f"{second_root}/A.flac"] = (b"audio", NOW)
    context.destination_entry = phone_entry
    context.destination_device = phone_entry.device
    pc_track = make_track("pc", PC_AUDIO, b"audio", track_id="pc-track")
    phone_track = make_track("phone", PHONE_AUDIO, b"audio", track_id="phone-track")
    mirror_track = make_track("phone", f"{second_root}/A.flac", b"audio", track_id="mirror-track")
    reads, _uow, _reader = make_reads(owners=owners_for(pc_track, phone_track, mirror_track))
    occurrence = TrackOccurrence(location=make_location("pc", PC_AUDIO), track_id=TrackId("pc-track"), line=1)
    translated = asyncio.run(reads.translate_occurrence(occurrence, context, source_digest=digest(b"audio")))
    assert translated.location.raw_path == PHONE_AUDIO


def test_translation_blocks_multiple_destinations_without_verified_content() -> None:
    context, _pc_transport, phone_transport = translation_context()
    second_root = "/storage/emulated/0/Downloads"
    phone_entry = make_entry(
        "phone",
        kind=DeviceKind.ANDROID,
        roots=(
            DeviceRoot(raw="/storage/emulated/0/Music", slot="music"),
            DeviceRoot(raw=second_root, slot="music"),
        ),
    )
    phone_transport._device = phone_entry.device
    phone_transport.files[f"{second_root}/A.flac"] = (b"audio", NOW)
    context.destination_entry = phone_entry
    context.destination_device = phone_entry.device
    pc_track = make_track("pc", PC_AUDIO, b"audio", track_id="pc-track")
    phone_track = make_track("phone", PHONE_AUDIO, b"audio", track_id="phone-track", with_hash=False)
    mirror_track = make_track("phone", f"{second_root}/A.flac", b"audio", track_id="mirror-track", with_hash=False)
    reads, _uow, _reader = make_reads(owners=owners_for(pc_track, phone_track, mirror_track))
    occurrence = TrackOccurrence(location=make_location("pc", PC_AUDIO), track_id=TrackId("pc-track"), line=1)
    with pytest.raises(PlaylistTranslationError) as caught:
        asyncio.run(reads.translate_occurrence(occurrence, context, source_digest=None))
    assert caught.value.code == "track_ambiguous"


def test_discover_readonly_requires_live_catalog_parity() -> None:
    discovery, _provider, pc_transport, phone_transport, store, _uow = setup_discovery()
    complete = asyncio.run(discovery.discover_readonly(DeviceId("pc"), DeviceId("phone")))
    assert complete.complete is True
    assert store.merges == 0

    phone_transport.files.pop(PHONE_PLAYLIST)
    stale = asyncio.run(discovery.discover_readonly(DeviceId("pc"), DeviceId("phone")))
    assert stale.complete is False

    phone_transport.files[PHONE_PLAYLIST] = (b"#EXTM3U\n", NOW)
    phone_transport.files["/storage/emulated/0/Music/Playlists/Unindexed.m3u8"] = (b"#EXTM3U\n", NOW)
    unindexed = asyncio.run(discovery.discover_readonly(DeviceId("pc"), DeviceId("phone")))
    assert unindexed.complete is False

    pc_transport.snapshot_complete = False
    incomplete = asyncio.run(discovery.discover_readonly(DeviceId("pc"), DeviceId("phone")))
    assert incomplete.complete is False
    assert store.merges == 0
