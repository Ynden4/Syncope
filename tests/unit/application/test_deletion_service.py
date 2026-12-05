"""Deletion service apply/resume/inspect and DB-only tests."""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime

import pytest

from factories.application import FakeProvider, FakeRegistry, make_entry
from factories.deletion import NOW, FakeDeletionDevice, FakePlanner, FakePublisher, FakeReader
from factories.paths import make_location
from factories.playlists import make_playlist
from factories.tracks import make_duration, make_tags
from syncope.application.deletion.errors import (
    DeletionConfirmationRequiredError,
    DeletionPlanNotResumableError,
    DeletionPlanStartedError,
    DeletionStalePlanError,
)
from syncope.application.deletion.models import (
    DeletionArtifact,
    DeletionStepState,
    DeletionTarget,
    PlaylistGuard,
)
from syncope.application.deletion.service import DeletionService
from syncope.db.database import Database
from syncope.domain.devices.models import DeviceKind
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import location_keys
from syncope.domain.playlists.models import PlaylistId
from syncope.domain.tracks.filters import TrackQuery
from syncope.domain.tracks.models import Track, TrackId, TrackLocationObservation

_FP = "a" * 64


def _facts(data: bytes) -> FilePrecondition:
    return FilePrecondition(size=len(data), modified_at=NOW)


def _observation(location, data: bytes) -> TrackLocationObservation:
    return TrackLocationObservation(
        location=location,
        size=len(data),
        modified_at=NOW,
        last_observed_at=NOW,
        source_task_id="task",
    )


def _entry():
    return make_entry("pc")


def _transport(entry, *, audio: bytes = b"audio", playlist_data=b"#EXTM3U\nC:\\Music\\Artist\\song.mp3\n"):
    transport = FakeDeletionDevice("pc", DeviceKind.WINDOWS, entry.roots)
    audio_location = make_location("pc", r"C:\Music\Artist\song.mp3")
    playlist = make_location("pc", r"C:\Music\Mix\mix.m3u8")
    transport.put(audio_location, audio)
    transport.put(playlist, playlist_data)
    return transport, audio_location, playlist, playlist_data


async def _add_track(database: Database, location, data: bytes, *, extra=()) -> Track:
    locations = frozenset({location, *extra})
    observations = tuple(_observation(item, data if item == location else b"external") for item in locations)
    track = Track(
        filename="song.mp3",
        duration=make_duration(),
        tags=make_tags(),
        locations=locations,
        track_id=TrackId("seed"),
        observations=observations,
    )
    async with database.unit_of_work() as uow:
        await uow.tracks.add_tracks([track])
        await uow.commit()
    return track


def _artifact(*, playlist: bool = True, verify_absence: bool = False) -> DeletionArtifact:
    audio = make_location("pc", r"C:\Music\Artist\song.mp3")
    mix = make_location("pc", r"C:\Music\Mix\mix.m3u8")
    data = b"#EXTM3U\nC:\\Music\\Artist\\song.mp3\n"
    original = DeletionTarget(mix, _facts(data), hashlib.sha256(data).hexdigest())
    guard = PlaylistGuard(original=original, output=b"#EXTM3U\n", removed_lines=(2,))
    target = DeletionTarget(audio, None if verify_absence else _facts(b"audio"))
    return DeletionArtifact(
        plan_id="d" * 32,
        mode="omni_track",
        selected_id="seed",
        device_fingerprint=_FP,
        matching_fingerprint=None,
        deletion_fingerprint="b" * 64,
        matches=(),
        owners=((TrackId("seed"), (audio,)),),
        unlinks=(target,),
        playlists=(guard,) if playlist else (),
        warnings=("catalog_only",) if playlist else ("catalog_only", "m3u8_purge_disabled"),
    )


async def _service(database: Database, transport, *, planner=None, publisher=None, reader=True):
    entry = _entry()
    registry = FakeRegistry(entry)
    provider = FakeProvider()
    provider.devices["pc"] = transport
    planner = planner or FakePlanner()
    publisher = publisher or FakePublisher(transport)
    service = DeletionService(
        database.unit_of_work,
        planner,  # type: ignore[arg-type]
        registry,
        provider,
        (lambda _entry, _transport: FakeReader(transport)) if reader else None,
        lambda _device, _transport: publisher,
    )
    return service, publisher, provider


async def _save(database: Database, artifact: DeletionArtifact) -> None:
    async with database.unit_of_work() as uow:
        await uow.deletion.save(artifact)
        await uow.commit()


async def _track_exists(database: Database, track_id: str = "seed") -> bool:
    async with database.unit_of_work() as uow:
        tracks = await uow.tracks.find(TrackQuery())
    return any(track.track_id.value == track_id for track in tracks.tracks)


async def _apply(service: DeletionService, artifact: DeletionArtifact):
    service._planner.artifact = artifact  # type: ignore[attr-defined]
    return await service.apply(artifact.plan_id, confirmed=True)


async def _resume(service: DeletionService, artifact: DeletionArtifact):
    service._planner.artifact = artifact  # type: ignore[attr-defined]
    return await service.resume(artifact.plan_id, confirmed=True)


async def _states(database: Database, plan_id: str) -> list[str]:
    async with database.unit_of_work() as uow:
        return [record.state.value for record in await uow.deletion.list_steps(plan_id)]


async def test_apply_runs_rewrite_unlink_then_catalog_atomically(database: Database) -> None:
    entry = _entry()
    track = await _add_track(database, make_location("pc", r"C:\Music\Artist\song.mp3"), b"audio")
    transport, _audio, mix, _data = _transport(entry)
    artifact = _artifact()
    await _save(database, artifact)
    service, publisher, _ = await _service(database, transport)

    result = await _apply(service, artifact)

    assert result["complete"] is True
    assert [step["state"] for step in result["steps"]] == ["done", "done", "done"]
    assert transport.files[location_keys(mix).path_key][0] == b"#EXTM3U\n"
    assert not await _track_exists(database)
    assert publisher.requests
    assert track.locations is not None


async def test_apply_logs_run_start_and_completion(database: Database, caplog: pytest.LogCaptureFixture) -> None:
    entry = _entry()
    await _add_track(database, make_location("pc", r"C:\Music\Artist\song.mp3"), b"audio")
    transport, _audio, _mix, _data = _transport(entry)
    artifact = _artifact()
    await _save(database, artifact)
    service, _publisher, _provider = await _service(database, transport)
    logging.getLogger("syncope.application.deletion.service").disabled = False
    caplog.set_level(logging.INFO, logger="syncope")

    result = await _apply(service, artifact)

    assert result["complete"] is True
    messages = [item.getMessage() for item in caplog.records if item.name.startswith("syncope")]
    assert f"deletion run started plan={artifact.plan_id} steps={len(artifact.steps())}" in messages
    assert f"deletion run finished plan={artifact.plan_id} complete=True" in messages


async def test_apply_requires_confirmation_and_is_not_repeated(database: Database) -> None:
    entry = _entry()
    await _add_track(database, make_location("pc", r"C:\Music\Artist\song.mp3"), b"audio")
    transport, *_ = _transport(entry)
    artifact = _artifact(playlist=False)
    await _save(database, artifact)
    service, _, _ = await _service(database, transport)

    with pytest.raises(DeletionConfirmationRequiredError):
        await service.apply(artifact.plan_id)
    await _apply(service, artifact)
    with pytest.raises(DeletionPlanStartedError):
        await _apply(service, artifact)


async def test_stale_fact_blocks_before_any_mutation(database: Database) -> None:
    entry = _entry()
    await _add_track(database, make_location("pc", r"C:\Music\Artist\song.mp3"), b"audio")
    transport, audio, _mix, _data = _transport(entry)
    artifact = _artifact(playlist=False)
    await _save(database, artifact)
    service, publisher, _ = await _service(database, transport)
    transport.put(audio, b"changed", datetime(2020, 1, 1, tzinfo=UTC))

    with pytest.raises(DeletionStalePlanError):
        await _apply(service, artifact)

    assert await _track_exists(database)
    assert not publisher.requests
    async with database.unit_of_work() as uow:
        assert await uow.deletion.is_started(artifact.plan_id) is False


async def test_verify_absence_noop_and_new_file_blocks(database: Database) -> None:
    entry = _entry()
    await _add_track(database, make_location("pc", r"C:\Music\Artist\song.mp3"), b"audio")
    transport, audio, _mix, _data = _transport(entry)
    transport.files.pop(location_keys(audio).path_key)
    artifact = _artifact(playlist=False, verify_absence=True)
    await _save(database, artifact)
    service, _, _ = await _service(database, transport)

    result = await _apply(service, artifact)
    assert result["complete"] is True
    assert transport.remove_calls == 0
    assert (await _states(database, artifact.plan_id))[0] == "done"


async def test_inspect_without_observe_does_not_touch_devices(database: Database) -> None:
    entry = _entry()
    await _add_track(database, make_location("pc", r"C:\Music\Artist\song.mp3"), b"audio")
    transport, *_ = _transport(entry)
    artifact = _artifact(playlist=False)
    await _save(database, artifact)
    service, _, provider = await _service(database, transport)

    result = await service.inspect(artifact.plan_id)
    assert result["complete"] is False
    assert [step["state"] for step in result["steps"]] == ["pending", "pending"]
    assert provider.calls == 0

    async with database.unit_of_work() as uow:
        await uow.deletion.transition(artifact.plan_id, 0, DeletionStepState.PENDING, DeletionStepState.RUNNING)
        await uow.deletion.transition(artifact.plan_id, 0, DeletionStepState.RUNNING, DeletionStepState.UNCERTAIN)
        await uow.commit()
    observed = await service.inspect(artifact.plan_id, observe=True)
    assert [step["observation"] for step in observed["steps"]] == ["original", None]
    assert (await _states(database, artifact.plan_id)) == ["uncertain", "pending"]


async def test_uncertain_rewrite_stops_and_resume_completes(database: Database) -> None:
    entry = _entry()
    await _add_track(database, make_location("pc", r"C:\Music\Artist\song.mp3"), b"audio")
    transport, *_ = _transport(entry)
    artifact = _artifact()
    await _save(database, artifact)
    service, publisher, _ = await _service(database, transport)
    publisher.mode = "uncertain"

    result = await _apply(service, artifact)
    assert result["complete"] is False
    assert [step["state"] for step in result["steps"]] == ["uncertain", "pending", "pending"]

    publisher.mode = "ok"
    resumed = await _resume(service, artifact)
    assert resumed["complete"] is True
    assert [step["state"] for step in resumed["steps"]] == ["done", "done", "done"]


async def test_resume_rejects_unstarted_and_completed(database: Database) -> None:
    entry = _entry()
    await _add_track(database, make_location("pc", r"C:\Music\Artist\song.mp3"), b"audio")
    transport, *_ = _transport(entry)
    artifact = _artifact(playlist=False)
    await _save(database, artifact)
    service, _, _ = await _service(database, transport)

    with pytest.raises(DeletionPlanNotResumableError):
        await _resume(service, artifact)
    await _apply(service, artifact)
    with pytest.raises(DeletionPlanNotResumableError):
        await _resume(service, artifact)


@pytest.mark.parametrize("failure", ["device", "deletion", "matching"])
async def test_three_fingerprints_block_apply(database: Database, failure: str) -> None:
    entry = _entry()
    await _add_track(database, make_location("pc", r"C:\Music\Artist\song.mp3"), b"audio")
    transport, *_ = _transport(entry)
    artifact = _artifact(playlist=False)
    await _save(database, artifact)
    planner = FakePlanner(
        device=failure != "device",
        deletion=failure != "deletion",
        matching=failure != "matching",
    )
    planner.artifact = artifact
    service, _, _ = await _service(database, transport, planner=planner)
    with pytest.raises(DeletionStalePlanError):
        await _apply(service, artifact)


async def test_db_only_track_and_playlist_deletion_without_transport(database: Database) -> None:
    entry = _entry()
    await _add_track(database, make_location("pc", r"C:\Music\Artist\song.mp3"), b"audio")
    playlist = make_playlist(playlist_id=PlaylistId("mix"))
    async with database.unit_of_work() as uow:
        await uow.playlists.add_playlists([playlist])
        await uow.commit()
    provider = FakeProvider()
    service = DeletionService(database.unit_of_work, FakePlanner(), FakeRegistry(entry), provider, None, None)
    with pytest.raises(DeletionConfirmationRequiredError):
        await service.delete_track_db(TrackId("seed"))

    result = await service.delete_track_db(TrackId("seed"), confirmed=True)
    assert result == {"kind": "track", "id": "seed", "removed": True}
    assert provider.calls == 0
    playlist_result = await service.delete_playlist_db(PlaylistId("mix"), confirmed=True)
    assert playlist_result["removed"] is True
    assert provider.calls == 0
    repeated = await service.delete_track_db(TrackId("seed"), confirmed=True)
    assert repeated["removed"] is False


async def test_playlist_device_apply_keeps_catalog(database: Database) -> None:
    entry = _entry()
    track = await _add_track(database, make_location("pc", r"C:\Music\Artist\song.mp3"), b"audio")
    playlist = make_playlist(playlist_id=PlaylistId("mix"))
    async with database.unit_of_work() as uow:
        await uow.playlists.add_playlists([playlist])
        await uow.commit()
    transport, _audio, mix, data = _transport(entry)
    artifact = DeletionArtifact(
        plan_id="e" * 32,
        mode="playlist_device",
        selected_id="mix",
        device_fingerprint=_FP,
        matching_fingerprint=None,
        deletion_fingerprint=hashlib.sha256(b"{}").hexdigest(),
        matches=(),
        owners=(),
        unlinks=(DeletionTarget(mix, _facts(data)),),
        playlists=(),
        warnings=("pair_unchanged",),
    )
    await _save(database, artifact)
    service, _, _ = await _service(database, transport)

    result = await _apply(service, artifact)
    assert result["complete"] is True
    assert track.track_id.value == "seed"
    assert await _track_exists(database)
    assert location_keys(mix).path_key not in transport.files
