"""Factories for matching application DTOs and scoped read fakes."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

from syncope.application.matching.ports import (
    MatchingReadRepositoryProtocol,
    MatchingSideScope,
    MatchingTrack,
    MatchSide,
)
from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.tracks.models import FileHash, TrackId, TrackLocationObservation


def make_hash(
    digest: str = "digest",
    *,
    hashed_bytes: int = 100,
    prefix_bytes: int | None = None,
    algorithm: str = "sha256",
    version: int = 1,
) -> FileHash:
    return FileHash(
        digest=digest,
        hashed_bytes=hashed_bytes,
        prefix_bytes=prefix_bytes,
        algorithm=algorithm,
        version=version,
    )


def make_observation(
    *,
    device_id: str = "pc",
    raw_path: str = r"C:\Music\song.mp3",
    size: int = 100,
    fast_hash: FileHash | None = None,
    full_hash: FileHash | None = None,
) -> TrackLocationObservation:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    return TrackLocationObservation(
        location=DeviceLocation(device_id=DeviceId(device_id), raw_path=raw_path),
        size=size,
        modified_at=now,
        last_observed_at=now,
        source_task_id="task",
        fast_hash=fast_hash,
        full_hash=full_hash,
    )


def make_matching_track(
    track_id: str,
    *,
    side: MatchSide = MatchSide.LOCAL,
    filename: str = "song.mp3",
    artist: str | None = "artist",
    title: str | None = "title",
    duration: int = 180,
    observations: tuple[TrackLocationObservation, ...] = (),
) -> MatchingTrack:
    return MatchingTrack(
        track_id=TrackId(track_id),
        filename=filename,
        artist=artist,
        title=title,
        duration=duration,
        side=side,
        observations=observations,
    )


class FakeMatchingReads(MatchingReadRepositoryProtocol):
    """One deterministic side loader with optional failure and gate."""

    def __init__(self, sides: dict[MatchSide, tuple[MatchingTrack, ...]]) -> None:
        self.sides = sides
        self.calls: list[MatchingSideScope] = []
        self.error: Exception | None = None
        self.before: Callable[[MatchingSideScope], None] | None = None

    async def load_side(self, scope: MatchingSideScope) -> tuple[MatchingTrack, ...]:
        self.calls.append(scope)
        if self.before is not None:
            self.before(scope)
        if self.error is not None:
            raise self.error
        return self.sides.get(scope.side, ())


class FakeMatchingUoW:
    def __init__(self, reads: FakeMatchingReads) -> None:
        self.matching_reads = reads

    async def __aenter__(self) -> FakeMatchingUoW:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def begin_read(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


class FakeMatchingUoWFactory:
    def __init__(self, reads: FakeMatchingReads) -> None:
        self.reads = reads

    def __call__(self) -> FakeMatchingUoW:
        return FakeMatchingUoW(self.reads)


__all__ = [
    "FakeMatchingReads",
    "FakeMatchingUoW",
    "FakeMatchingUoWFactory",
    "make_hash",
    "make_matching_track",
    "make_observation",
]
