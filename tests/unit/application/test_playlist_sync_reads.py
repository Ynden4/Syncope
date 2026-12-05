"""Suppressed cleanup lines are dropped before catalog/audio resolution."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from factories.playlist_sync import build_sides, header, make_track
from syncope.application.playlists.sync.planner import PlaylistSyncPlanner
from syncope.config.models import AppConfig
from syncope.config.pairs import PlaylistPairsConfig
from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import DeviceLocation, location_keys

PC_A = r"C:\Music\A.flac"
PH_A = "/storage/emulated/0/Music/A.flac"
PC_PL = r"C:\Music\Playlists\Mix.m3u8"
PH_PL = "/storage/emulated/0/Music/Playlists/Mix.m3u8"
PLAN_ID = UUID(bytes=bytes(16), version=4).hex


class _Registry:
    def __init__(self, *entries: Any) -> None:
        self.entries = {entry.device_id.value: entry for entry in entries}

    def get(self, device_id: DeviceId):
        return self.entries[device_id.value]


class _Lease:
    def __init__(self, transport: Any) -> None:
        self.device = transport

    async def aclose(self) -> None:
        return None


class _Provider:
    def __init__(self, sides: Any) -> None:
        self.sides = sides

    def unavailable_reason(self, entry) -> str | None:
        del entry
        return None

    async def acquire(self, entry):
        transport = self.sides.pc_transport if entry.device_id.value == "pc" else self.sides.phone_transport
        return _Lease(transport)


def _config() -> AppConfig:
    return AppConfig.model_validate(
        {
            "schema_version": 1,
            "devices": {
                "master": "pc",
                "items": [
                    {"id": "pc", "kind": "windows", "name": "PC"},
                    {"id": "phone", "kind": "android", "name": "Phone", "serial": "s"},
                ],
            },
        }
    )


def _pairs() -> PlaylistPairsConfig:
    return PlaylistPairsConfig.model_validate(
        {
            "schema_version": 1,
            "pairs": [
                {
                    "id": "pair-1",
                    "name": "Mix",
                    "source": "manual",
                    "matched_by": "manual",
                    "master": "pc",
                    "refs": {
                        "pc": {"path": PC_PL, "name": "Mix"},
                        "phone": {"path": PH_PL, "name": "Mix"},
                    },
                }
            ],
        }
    )


def _sides():
    pc_track = make_track("pc", PC_A, b"a", track_id="pc-a")
    return build_sides(
        pc_playlist=f"#EXTM3U\n#EXTINF:1,A\n{PC_A}\n".encode(),
        phone_playlist=b"#EXTM3U\n",
        pc_audio={PC_A: b"a"},
        pc_tracks=(pc_track,),
        headers=(header("pc", PC_PL, "Mix"), header("phone", PH_PL, "Mix")),
    )


async def test_read_copy_drops_suppressed_line_before_owner_lookup() -> None:
    sides = _sides()
    key = location_keys(DeviceLocation(DeviceId("pc"), PC_A)).path_key
    copy = await sides.reads.read_copy(
        sides.pc_entry,
        sides.pc_transport,
        DeviceLocation(DeviceId("pc"), PC_PL),
        suppressed_path_keys=frozenset({("pc", key)}),
    )
    assert copy.occurrences == ()


async def test_projected_copy_is_rendered_without_a_live_target_file() -> None:
    from factories.playlist_sync import NOW
    from syncope.application.playlists.sync.models import CopyProjection, ProjectedCopy
    from syncope.domain.paths.models import DeviceLocation as Location
    from syncope.domain.tracks.models import TrackId

    sides = _sides()
    planner = PlaylistSyncPlanner(
        sides.reads,
        _Registry(sides.pc_entry, sides.phone_entry),
        _Provider(sides),
        _config(),
        _pairs(),
        plan_id_factory=lambda: PLAN_ID,
    )
    preparation = await planner.prepare(DeviceId("pc"), DeviceId("phone"), "pair-1")
    projection = CopyProjection(
        copies=(
            ProjectedCopy(
                track_id=TrackId("pc-a"),
                target=Location(DeviceId("phone"), PH_A),
                expected_size=1,
                expected_modified_at=NOW,
            ),
        )
    )
    plan = await planner.plan(preparation, projection=projection, schema_version=3)
    writes = [write for write in plan.writes if write.target.location.device_id == DeviceId("phone")]
    assert writes
    assert PH_A in writes[0].output_utf8
    guards = [guard for pair in plan.pairs for guard in pair.audio_guards if guard.projected]
    assert guards
    assert guards[0].fact.location.raw_path == PH_A
    assert guards[0].track_id == TrackId("pc-a")
