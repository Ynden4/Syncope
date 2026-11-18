"""Catalog repository: observations, physical uniqueness and legacy-safe facts."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from syncope.db.database import Database
from syncope.db.errors import DuplicateLocationError
from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import DeviceLocation, location_keys_from_raw
from syncope.domain.tracks.filters import TrackIdFilter, TrackQuery
from syncope.domain.tracks.models import (
    FileHash,
    Track,
    TrackDuration,
    TrackId,
    TrackLocationObservation,
    TrackTags,
)

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


def location(raw: str = r"C:\Music\song.mp3", device: str = "pc") -> DeviceLocation:
    return DeviceLocation(device_id=DeviceId(device), raw_path=raw)


def observation(loc: DeviceLocation, *, size: int = 100) -> TrackLocationObservation:
    return TrackLocationObservation(
        location=loc,
        size=size,
        modified_at=NOW,
        last_observed_at=NOW,
        source_task_id="task-1",
        fast_hash=FileHash(digest="a" * 64, hashed_bytes=min(size, 10), prefix_bytes=10),
    )


def make_track(*, raw: str = r"C:\Music\song.mp3", size: int = 100, title: str = "Title") -> Track:
    loc = location(raw)
    return Track(
        filename=raw.rsplit("\\", 1)[-1],
        duration=TrackDuration(10),
        tags=TrackTags(artist="Artist", title=title),
        locations=frozenset({loc}),
        observations=(observation(loc, size=size),),
    )


async def find(database: Database, track_id: TrackId) -> Track:
    async with database.unit_of_work() as uow:
        found = await uow.tracks.find(TrackQuery(filters=(TrackIdFilter(track_id),), include_deleted=True))
    assert len(found.tracks) == 1
    return found.tracks[0]


async def test_catalog_round_trip_preserves_observation_facts(database: Database) -> None:
    track = make_track()
    async with database.unit_of_work() as uow:
        await uow.catalog.apply_batch([track], [])
        await uow.commit()

    loaded = await find(database, track.track_id)
    assert loaded.track_id == track.track_id
    assert loaded.observations == track.observations
    assert loaded.locations == track.locations


async def test_lookup_returns_soft_deleted_track(database: Database) -> None:
    track = make_track()
    async with database.unit_of_work() as uow:
        await uow.catalog.apply_batch([track], [])
        await uow.commit()
    async with database.unit_of_work() as uow:
        await uow.tracks.remove_tracks([track.track_id])
        await uow.commit()

    physical = location_keys_from_raw(r"C:\Music\song.mp3").path_key
    async with database.unit_of_work() as uow:
        mapping = await uow.catalog.lookup_locations([(DeviceId("pc"), physical)])
    found = mapping[("pc", physical)]
    assert found.track_id == track.track_id
    assert found.is_deleted is True


async def test_apply_batch_updates_in_place_and_keeps_track_id(database: Database) -> None:
    track = make_track(size=100, title="Before")
    async with database.unit_of_work() as uow:
        await uow.catalog.apply_batch([track], [])
        await uow.commit()

    loc = location()
    updated = Track(
        filename="song.mp3",
        duration=TrackDuration(20),
        tags=TrackTags(artist="Artist", title="After"),
        locations=frozenset({loc}),
        track_id=track.track_id,
        observations=(observation(loc, size=200),),
    )
    async with database.unit_of_work() as uow:
        await uow.catalog.apply_batch([], [updated])
        await uow.commit()

    loaded = await find(database, track.track_id)
    assert loaded.tags.title == "After"
    assert loaded.duration.value == 20
    assert loaded.observations[0].size == 200
    assert loaded.locations == frozenset({loc})


async def test_physical_path_is_unique_across_tracks(database: Database) -> None:
    first = make_track()
    second = make_track()
    async with database.unit_of_work() as uow:
        await uow.catalog.apply_batch([first], [])
        await uow.commit()
    with pytest.raises(DuplicateLocationError):
        async with database.unit_of_work() as uow:
            await uow.catalog.apply_batch([second], [])
            await uow.commit()


async def test_save_tracks_preserves_retained_location_facts(database: Database) -> None:
    track = make_track()
    async with database.unit_of_work() as uow:
        await uow.catalog.apply_batch([track], [])
        await uow.commit()

    stripped = Track(
        filename=track.filename,
        duration=track.duration,
        tags=TrackTags(artist="Artist", title="Renamed"),
        locations=track.locations,
        track_id=track.track_id,
    )
    async with database.unit_of_work() as uow:
        await uow.tracks.save_tracks([stripped])
        await uow.commit()

    loaded = await find(database, track.track_id)
    assert loaded.tags.title == "Renamed"
    assert loaded.observations == track.observations


async def test_legacy_location_without_facts_has_no_observation(database: Database) -> None:
    loc = location()
    legacy = Track(
        filename="song.mp3",
        duration=TrackDuration(10),
        tags=TrackTags(),
        locations=frozenset({loc}),
        observations=(),
    )
    async with database.unit_of_work() as uow:
        await uow.tracks.add_tracks([legacy])
        await uow.commit()

    loaded = await find(database, legacy.track_id)
    assert loaded.locations == frozenset({loc})
    assert loaded.observations == ()
