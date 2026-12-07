"""Deletion planning over catalog facts and managed M3U8 copies."""

from __future__ import annotations

import hashlib
from dataclasses import replace

import pytest

from factories.application import FakeProvider, FakeRegistry, make_entry
from factories.deletion import NOW, FakeDeletionDevice, FakePublisher, FakeReader
from factories.paths import make_location
from factories.playlists import make_playlist
from factories.tracks import make_duration, make_tags
from syncope.application.deletion.errors import DeletionInvalidTargetError
from syncope.application.deletion.planner import DeletionPlanner
from syncope.config.converters import to_deletion_planning_settings, to_matching_settings
from syncope.config.models import AppConfig, DevicesConfig, WindowsDeviceConfig
from syncope.db.database import Database
from syncope.domain.devices.models import DeviceKind
from syncope.domain.playlists.models import PlaylistId
from syncope.domain.tracks.models import FileHash, Track, TrackId, TrackLocationObservation

_FP = "a" * 64


def _track(location, data: bytes) -> Track:
    return Track(
        filename="song.mp3",
        duration=make_duration(),
        tags=make_tags(),
        locations=frozenset({location}),
        track_id=TrackId("seed"),
        observations=(
            TrackLocationObservation(
                location=location,
                size=len(data),
                modified_at=NOW,
                last_observed_at=NOW,
                source_task_id="scan",
                full_hash=FileHash(
                    algorithm="sha256",
                    version=1,
                    prefix_bytes=None,
                    hashed_bytes=len(data),
                    digest=hashlib.sha256(data).hexdigest(),
                ),
            ),
        ),
    )


async def _seed(database: Database, track: Track, playlist: PlaylistId | None = None) -> None:
    async with database.unit_of_work() as uow:
        await uow.tracks.add_tracks([track])
        if playlist is not None:
            await uow.playlists.add_playlists([make_playlist(playlist_id=playlist)])
        await uow.commit()


def _planner(database: Database, entry, transport) -> DeletionPlanner:
    provider = FakeProvider()
    provider.devices[entry.device_id.value] = transport
    config = AppConfig(
        schema_version=1,
        devices=DevicesConfig(
            master="pc",
            items=(WindowsDeviceConfig(kind="windows", id="pc", name="pc"),),
        ),
    )
    return DeletionPlanner(
        FakeRegistry(entry),
        provider,
        database.unit_of_work,
        object(),  # type: ignore[arg-type]
        to_deletion_planning_settings(config),
        None,
        lambda _entry, _transport: FakeReader(transport),
        lambda _device, _transport: FakePublisher(transport),
    )


async def test_plan_track_device_builds_guarded_rewrite_and_unlink(database: Database) -> None:
    entry = make_entry("pc")
    audio = make_location("pc", r"C:\Music\Artist\song.mp3")
    mix = make_location("pc", r"C:\Music\Mix\mix.m3u8")
    data = b"#EXTM3U\nC:\\Music\\Artist\\song.mp3\n"
    transport = FakeDeletionDevice("pc", DeviceKind.WINDOWS, entry.roots)
    transport.put(audio, b"audio")
    transport.put(mix, data)
    await _seed(database, _track(audio, b"audio"))
    artifact = await _planner(database, entry, transport).plan_track_device(TrackId("seed"), entry.device_id, None)
    assert artifact.mode == "track_device"
    assert len(artifact.unlinks) == 1
    assert artifact.unlinks[0].sha256 == hashlib.sha256(b"audio").hexdigest()
    assert len(artifact.playlists) == 1
    assert artifact.playlists[0].removed_lines == (2,)
    assert artifact.playlists[0].output == b"#EXTM3U\n"
    assert "catalog_unchanged" in artifact.warnings


async def test_plan_omni_off_deletes_only_selected_track_and_playlists(database: Database) -> None:
    entry = make_entry("pc")
    audio = make_location("pc", r"C:\Music\Artist\song.mp3")
    mix = make_location("pc", r"C:\Music\Mix\mix.m3u8")
    data = b"#EXTM3U\n#EXTINF:1,A\nC:\\Music\\Artist\\song.mp3\n#EXTINF:2,B\nC:\\Music\\Other\\b.mp3\n"
    transport = FakeDeletionDevice("pc", DeviceKind.WINDOWS, entry.roots)
    transport.put(audio, b"audio")
    transport.put(mix, data)
    await _seed(database, _track(audio, b"audio"))
    artifact = await _planner(database, entry, transport).plan_omni_track(TrackId("seed"), matched_copies="off")
    assert artifact.mode == "omni_track"
    assert artifact.track_ids == ("seed",)
    assert artifact.matching_fingerprint is None
    assert artifact.playlists[0].removed_lines == (3,)
    assert artifact.playlists[0].output == b"#EXTM3U\n#EXTINF:2,B\nC:\\Music\\Other\\b.mp3\n"
    assert "catalog_only" in artifact.warnings


async def test_plan_playlist_device_keeps_catalog(database: Database) -> None:
    entry = make_entry("pc")
    mix = make_location("pc", r"C:\Music\Mix\mix.m3u8")
    data = b"#EXTM3U\nC:\\Music\\Artist\\song.mp3\n"
    transport = FakeDeletionDevice("pc", DeviceKind.WINDOWS, entry.roots)
    transport.put(mix, data)
    async with database.unit_of_work() as uow:
        await uow.playlists.add_playlists([make_playlist(playlist_id=PlaylistId("mix"), location=mix)])
        await uow.commit()
    artifact = await _planner(database, entry, transport).plan_playlist_device(PlaylistId("mix"))
    assert artifact.mode == "playlist_device"
    assert artifact.owners == ()
    assert artifact.unlinks[0].expected is not None
    assert artifact.unlinks[0].sha256 == hashlib.sha256(data).hexdigest()
    assert "pair_unchanged" in artifact.warnings


async def test_unknown_selected_track_is_invalid(database: Database) -> None:
    entry = make_entry("pc")
    transport = FakeDeletionDevice("pc", DeviceKind.WINDOWS, entry.roots)
    with pytest.raises(DeletionInvalidTargetError):
        await _planner(database, entry, transport).plan_track_device(TrackId("missing"), entry.device_id, None)


async def test_plan_omni_accepted_copy_uses_matching_service(database: Database) -> None:
    from factories.tracks import make_track as _make_track
    from syncope.application.matching.service import MatchingService

    pc = make_entry("pc")
    phone = make_entry(
        "phone", kind=__import__("syncope.domain.devices.models", fromlist=["DeviceKind"]).DeviceKind.ANDROID
    )
    pc_location = make_location("pc", r"C:\Music\Artist\song.mp3")
    phone_location = make_location("phone", "/storage/emulated/0/Music/Artist/song.mp3")
    seed = replace(
        _make_track(track_id=TrackId("seed"), locations=frozenset({pc_location}), filename="song.mp3"),
        observations=(
            TrackLocationObservation(
                location=pc_location,
                size=5,
                modified_at=NOW,
                last_observed_at=NOW,
                source_task_id="scan",
            ),
        ),
    )
    copy = replace(
        _make_track(track_id=TrackId("copy"), locations=frozenset({phone_location}), filename="song.mp3"),
        observations=(
            TrackLocationObservation(
                location=phone_location,
                size=5,
                modified_at=NOW,
                last_observed_at=NOW,
                source_task_id="scan",
            ),
        ),
    )
    pc_transport = FakeDeletionDevice("pc", DeviceKind.WINDOWS, pc.roots)
    phone_transport = FakeDeletionDevice("phone", DeviceKind.ANDROID, phone.roots)
    pc_transport.put(pc_location, b"audio")
    phone_transport.put(phone_location, b"audio")
    await _seed(database, seed)
    async with database.unit_of_work() as uow:
        await uow.tracks.add_tracks([copy])
        await uow.commit()
    provider = FakeProvider()
    provider.devices["pc"] = pc_transport
    provider.devices["phone"] = phone_transport
    config = AppConfig(
        schema_version=1,
        devices=DevicesConfig(
            master="pc",
            items=(
                WindowsDeviceConfig(kind="windows", id="pc", name="pc"),
                WindowsDeviceConfig(kind="windows", id="phone", name="phone"),
            ),
        ),
    )
    planner = DeletionPlanner(
        FakeRegistry(pc, phone),
        provider,
        database.unit_of_work,
        MatchingService(database.unit_of_work, to_matching_settings(config)),
        to_deletion_planning_settings(config),
        None,
        lambda _entry, _transport: FakeReader(_transport),
        lambda _device, _transport: FakePublisher(_transport),
    )
    artifact = await planner.plan_omni_track(TrackId("seed"), matched_copies="accepted")
    assert artifact.track_ids == ("copy", "seed")


async def test_plan_omni_seed_without_locations_still_deletes_catalog(database: Database) -> None:
    entry = make_entry("pc")
    transport = FakeDeletionDevice("pc", DeviceKind.WINDOWS, entry.roots)
    seed = _track(make_location("pc", r"C:\Music\Artist\song.mp3"), b"audio")
    seed = replace(seed, locations=frozenset(), observations=())
    async with database.unit_of_work() as uow:
        await uow.tracks.add_tracks([seed])
        await uow.commit()
    artifact = await _planner(database, entry, transport).plan_omni_track(TrackId("seed"), matched_copies="off")
    assert artifact.owners == ((TrackId("seed"), ()),)
    assert [step.kind for step in artifact.steps()] == ["delete_catalog"]
