"""Domain values of the catalog slice: hashes, observations and validation."""

from datetime import UTC, datetime

import pytest

from syncope.domain.catalog.errors import InvalidCatalogObservationError
from syncope.domain.catalog.models import (
    AudioFileObservation,
    AudioMetadata,
    CatalogDiagnostic,
    CatalogDiagnosticKind,
    HashOutcome,
    MetadataResult,
    MetadataStatus,
)
from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.tracks.errors import InvalidTrackObservationError
from syncope.domain.tracks.models import (
    FileHash,
    Track,
    TrackDuration,
    TrackLocationObservation,
    TrackTags,
)


def location(raw: str = r"C:\Music\song.mp3", device: str = "pc") -> DeviceLocation:
    return DeviceLocation(device_id=DeviceId(device), raw_path=raw)


def observation(**kwargs) -> TrackLocationObservation:
    now = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
    values = {
        "location": location(),
        "size": 100,
        "modified_at": now,
        "last_observed_at": now,
        "source_task_id": "task-1",
    }
    values.update(kwargs)
    return TrackLocationObservation(**values)


def test_file_hash_validates_digest_and_coverage() -> None:
    digest = "a" * 64
    assert FileHash(digest=digest, hashed_bytes=10, prefix_bytes=10).hashed_bytes == 10
    with pytest.raises(InvalidTrackObservationError):
        FileHash(digest="", hashed_bytes=0)
    with pytest.raises(InvalidTrackObservationError):
        FileHash(digest=digest, hashed_bytes=-1)
    with pytest.raises(InvalidTrackObservationError):
        FileHash(digest=digest, hashed_bytes=11, prefix_bytes=10)
    with pytest.raises(InvalidTrackObservationError):
        FileHash(digest=digest, hashed_bytes=1, version=0)


def test_location_observation_requires_aware_timestamps_and_task() -> None:
    assert observation().size == 100
    with pytest.raises(InvalidTrackObservationError):
        observation(modified_at=datetime(2026, 11, 18, 12, 0))
    with pytest.raises(InvalidTrackObservationError):
        observation(source_task_id="  ")
    with pytest.raises(InvalidTrackObservationError):
        observation(size=-1)


def test_track_observations_must_match_known_locations() -> None:
    loc = location()
    track = Track(
        filename="song.mp3",
        duration=TrackDuration(10),
        tags=TrackTags(),
        locations=frozenset({loc}),
        observations=(observation(location=loc),),
    )
    assert track.observations[0].location == loc
    with pytest.raises(InvalidTrackObservationError):
        Track(
            filename="song.mp3",
            duration=TrackDuration(10),
            locations=frozenset({loc}),
            observations=(observation(location=location(r"C:\Music\other.mp3")),),
        )
    with pytest.raises(InvalidTrackObservationError):
        Track(
            filename="song.mp3",
            duration=TrackDuration(10),
            locations=None,
            observations=(observation(location=loc),),
        )
    with pytest.raises(InvalidTrackObservationError):
        Track(
            filename="song.mp3",
            duration=TrackDuration(10),
            locations=frozenset({loc}),
            observations=(observation(location=loc), observation(location=loc)),
        )


def test_audio_file_observation_normalizes_extension_and_rejects_unsafe_values() -> None:
    now = datetime(2026, 11, 18, tzinfo=UTC)
    value = AudioFileObservation(location=location(), extension=".FLAC", size=1, modified_at=now)
    assert value.extension == "flac"
    with pytest.raises(InvalidCatalogObservationError):
        AudioFileObservation(location=location(), extension="", size=1, modified_at=now)
    with pytest.raises(InvalidCatalogObservationError):
        AudioFileObservation(location=location(), extension="mp3", size=-1, modified_at=now)
    with pytest.raises(InvalidCatalogObservationError):
        AudioFileObservation(location=location(), extension="mp3", size=1, modified_at=datetime(2026, 1, 1))


def test_metadata_result_only_parsed_carries_metadata() -> None:
    metadata = AudioMetadata(tags=TrackTags(), duration=TrackDuration(1))
    assert MetadataResult(status=MetadataStatus.PARSED, metadata=metadata).ok is True
    with pytest.raises(InvalidCatalogObservationError):
        MetadataResult(status=MetadataStatus.PARSED)
    with pytest.raises(InvalidCatalogObservationError):
        MetadataResult(status=MetadataStatus.READ_ERROR, metadata=metadata)


def test_hash_outcome_counts_hash_diagnostics() -> None:
    diagnostic = CatalogDiagnostic(
        path=r"C:\Music\song.mp3",
        kind=CatalogDiagnosticKind.HASH_ERROR,
        message="failed",
    )
    assert HashOutcome(diagnostics=(diagnostic,)).errors == 1
    assert HashOutcome().errors == 0
