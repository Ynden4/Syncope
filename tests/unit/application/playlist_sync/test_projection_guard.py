"""Projected audio guards require the sealed COPY journal verifier."""

from __future__ import annotations

from uuid import uuid4

from factories.playlist_plans import CREATED, digest, fact, make_pair, make_write
from syncope.application.playlists.sync.models import AudioGuard, FrozenPlaylistPlan
from syncope.application.playlists.sync.writer import PlaylistSyncWriter
from syncope.domain.sync.models import FileEvidence
from syncope.domain.tracks.models import TrackId

PH_A = "/storage/emulated/0/Music/A.flac"
PH_PL = "/storage/emulated/0/Music/Playlists/Mix.m3u8"


class _Reads:
    async def verify_playlist_fact(self, fact, device, transport, *, hashing=None):
        del fact, device, transport, hashing
        return True

    async def verify_audio_guard(self, guard, device, transport, *, hashing=None):
        del guard, device, transport, hashing
        return True


class _Publisher:
    def __init__(self) -> None:
        self.calls = 0

    async def supports(self, location):
        del location
        self.calls += 1
        return False


async def test_projected_guard_without_verifier_fails_closed() -> None:
    guard = AudioGuard(
        fact=FileEvidence(
            location=fact("phone", PH_A).location,
            size=1,
            modified_at=CREATED,
            sha256=None,
        ),
        track_id=TrackId("pc-a"),
        projected=True,
    )
    plan = FrozenPlaylistPlan(
        plan_id=uuid4().hex,
        created_at=CREATED,
        left_device_id=make_pair().left.location.device_id,
        right_device_id=fact("phone", PH_PL).location.device_id,
        requested_pair_id=None,
        config_fingerprint=digest("config"),
        pairs=(make_pair(audio_guards=(guard,), right=fact("phone", PH_PL)),),
        writes=(make_write(target=fact("phone", PH_PL)),),
        schema_version=3,
        algorithm_version=3,
    )
    publisher = _Publisher()
    writer = PlaylistSyncWriter(_Reads(), lambda device, transport: publisher)  # type: ignore[arg-type]
    outcomes = await writer.apply(
        plan,
        {
            plan.left_device_id: (_EmptyEntry(), object()),
            plan.right_device_id: (_EmptyEntry(), object()),
        },  # type: ignore[dict-item]
    )
    assert outcomes
    assert all(outcome.code == "playlist_plan_stale" for outcome in outcomes)
    assert publisher.calls == 0


class _EmptyEntry:
    device = object()
    device_id = type("ID", (), {"value": "x"})()


__all__ = ["CREATED"]
