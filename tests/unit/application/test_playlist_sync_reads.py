"""Suppressed cleanup lines are dropped before catalog/audio resolution."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest

from factories.playlist_sync import build_sides, header, make_track
from syncope.application.evidence import TransportEvidenceReader
from syncope.application.playlists.sync.errors import PlaylistCopyClaimedError
from syncope.application.playlists.sync.missing import (
    MissingEntriesPolicy,
    MissingScope,
    MissingSide,
)
from syncope.application.playlists.sync.planner import PlaylistSyncPlanner
from syncope.config.converters import to_playlist_sync_settings
from syncope.config.models import AppConfig, MissingEntriesMode
from syncope.config.pairs import PlaylistPairsConfig
from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.playlists.publish import claim_bytes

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


def _missing_policy(mode: MissingEntriesMode, sides: Any) -> MissingEntriesPolicy:
    assert sides.pc_entry.device is not None and sides.phone_entry.device is not None
    scope = MissingScope(
        slot="music",
        left=(
            MissingSide(
                entry=sides.pc_entry,
                transport=sides.pc_transport,
                root=sides.pc_entry.device.roots[0],
            ),
        ),
        right=(
            MissingSide(
                entry=sides.phone_entry,
                transport=sides.phone_transport,
                root=sides.phone_entry.device.roots[0],
            ),
        ),
    )
    return MissingEntriesPolicy(mode, (scope,), TransportEvidenceReader())


async def test_read_copy_reports_both_absent_lines_without_resolving_them() -> None:
    sides = _sides()
    missing_pc = r"C:\Music\Missing.flac"
    data = f"#EXTM3U\n#EXTINF:1,A\n{PC_A}\n{missing_pc}\n".encode()
    sides.pc_transport.files[PC_PL] = (data, sides.pc_transport.files[PC_PL][1])
    sides.readers["pc"].data = data
    copy = await sides.reads.read_copy(
        sides.pc_entry,
        sides.pc_transport,
        DeviceLocation(DeviceId("pc"), PC_PL),
        missing_entries=_missing_policy(MissingEntriesMode.REPORT, sides),
    )
    assert len(copy.occurrences) == 1
    assert [report.line for report in copy.missing_reports] == [4]
    assert copy.missing_removed == ()


async def test_read_copy_removes_both_absent_lines_before_resolution() -> None:
    sides = _sides()
    missing_pc = r"C:\Music\Missing.flac"
    data = f"#EXTM3U\n#EXTINF:1,A\n{PC_A}\n{missing_pc}\n".encode()
    sides.pc_transport.files[PC_PL] = (data, sides.pc_transport.files[PC_PL][1])
    sides.readers["pc"].data = data
    copy = await sides.reads.read_copy(
        sides.pc_entry,
        sides.pc_transport,
        DeviceLocation(DeviceId("pc"), PC_PL),
        missing_entries=_missing_policy(MissingEntriesMode.REMOVE, sides),
    )
    assert len(copy.occurrences) == 1
    assert copy.missing_reports == ()
    assert [report.line for report in copy.missing_removed] == [4]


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
        to_playlist_sync_settings(_config()),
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


async def test_read_copy_reports_an_unfinished_create_claim() -> None:
    sides = _sides()
    token = "0123456789abcdef0123456789abcdef"
    marker = claim_bytes(token)
    sides.pc_transport.files[PC_PL] = (marker, sides.pc_transport.files[PC_PL][1])
    sides.readers["pc"].data = marker
    with pytest.raises(PlaylistCopyClaimedError) as error:
        await sides.reads.read_copy(
            sides.pc_entry,
            sides.pc_transport,
            DeviceLocation(DeviceId("pc"), PC_PL),
        )
    assert error.value.token == token
