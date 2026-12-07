"""Planner tests: scope freezing, merge, dedupe, rendering and blockers."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import pytest

import factories.playlist_sync as harness
from syncope.application.errors import DeviceDisabledError, InvalidRequestError
from syncope.application.playlists.sync.models import FrozenPlaylistPlan
from syncope.application.playlists.sync.planner import PlaylistSyncPlanner
from syncope.application.settings.pairs import DirectoryPairs, PlaylistPairs
from syncope.config.converters import to_directory_pairs, to_playlist_pairs, to_playlist_sync_settings
from syncope.config.models import AppConfig, MissingEntriesMode
from syncope.config.pairs import DirectoryPairsConfig, PlaylistPairsConfig
from syncope.domain.devices.models import DeviceId
from syncope.domain.playlists.publish import claim_bytes

PC_A = r"C:\Music\A.flac"
PC_B = r"C:\Music\B.flac"
PH_A = "/storage/emulated/0/Music/A.flac"
PH_B = "/storage/emulated/0/Music/B.flac"
PC_PL = r"C:\Music\Playlists\Mix.m3u8"
PH_PL = "/storage/emulated/0/Music/Playlists/Mix.m3u8"

PLAN_ID = UUID(bytes=bytes(16), version=4).hex

PC_TRACKS = (
    harness.make_track("pc", PC_A, b"a", track_id="pc-a"),
    harness.make_track("pc", PC_B, b"b", track_id="pc-b"),
    harness.make_track("phone", PH_A, b"a", track_id="ph-a"),
    harness.make_track("phone", PH_B, b"b", track_id="ph-b"),
)


def app_config(
    *,
    master: str = "bidirectional",
    duplicates: str = "off",
    playlist_extensions: tuple[str, ...] = ("m3u8",),
    create_missing: bool = False,
) -> AppConfig:
    data: dict[str, Any] = {
        "schema_version": 1,
        "devices": {
            "master": master,
            "items": [
                {"id": "pc", "kind": "windows", "name": "PC"},
                {"id": "phone", "kind": "android", "name": "Phone", "serial": "serial"},
                {"id": "abc", "kind": "android", "name": "Other", "serial": "abc"},
            ],
        },
        "playlists": {"duplicates": duplicates, "create_missing": create_missing},
        "library": {"playlist_extensions": list(playlist_extensions)},
    }
    return AppConfig.model_validate(data)


def pair_row(
    *,
    pair_id: str = "pair-1",
    master: str | None = None,
    enabled: bool = True,
    left_duplicates: str | None = None,
    right_duplicates: str | None = None,
    pc_path: str = PC_PL,
    phone_path: str | None = PH_PL,
) -> dict[str, Any]:
    refs: dict[str, Any] = {
        "pc": {"playlist_id": None, "path": pc_path, "name": "Mix", "duplicates": left_duplicates},
    }
    if phone_path is not None:
        refs["phone"] = {"playlist_id": None, "path": phone_path, "name": "Mix", "duplicates": right_duplicates}
    return {
        "id": pair_id,
        "name": "Mix",
        "source": "manual",
        "confidence": None,
        "matched_by": "manual",
        "master": master,
        "enabled": enabled,
        "refs": refs,
    }


def pairs_config(*rows: dict[str, Any]) -> PlaylistPairs:
    return to_playlist_pairs(PlaylistPairsConfig.model_validate({"schema_version": 1, "pairs": list(rows)}))


class FakeRegistry:
    def __init__(self, *entries: Any) -> None:
        self.entries = {entry.device_id.value: entry for entry in entries}

    def list(self):
        return tuple(self.entries.values())

    def get(self, device_id: DeviceId):
        from syncope.application.errors import UnknownDeviceError

        if device_id.value not in self.entries:
            raise UnknownDeviceError(device_id.value)
        return self.entries[device_id.value]


class FakeLease:
    def __init__(self, transport: Any) -> None:
        self.device = transport

    async def aclose(self) -> None:
        return None


class FakeProvider:
    def __init__(self, sides: Any, *, unavailable: str | None = None) -> None:
        self.sides = sides
        self.unavailable = unavailable

    def unavailable_reason(self, entry) -> str | None:
        return self.unavailable

    async def acquire(self, entry):
        return FakeLease(self.sides.pc_transport if entry.device_id.value == "pc" else self.sides.phone_transport)


def build(
    *,
    pc: bytes,
    phone: bytes,
    pc_audio: dict[str, bytes] | None = None,
    phone_audio: dict[str, bytes] | None = None,
    pc_tracks: tuple = (),
    phone_tracks: tuple = (),
    master: str = "bidirectional",
    duplicates: str = "off",
    rows: tuple[dict[str, Any], ...] = (),
    playlist_extensions: tuple[str, ...] = ("m3u8",),
    create_missing: bool = False,
    directory_pairs: DirectoryPairs | None = None,
) -> tuple[PlaylistSyncPlanner, Any, PlaylistPairs]:
    sides = harness.build_sides(
        pc_playlist=pc,
        phone_playlist=phone,
        pc_audio=pc_audio,
        phone_audio=phone_audio,
        pc_tracks=pc_tracks,
        phone_tracks=phone_tracks,
    )
    config = app_config(
        master=master,
        duplicates=duplicates,
        playlist_extensions=playlist_extensions,
        create_missing=create_missing,
    )
    pairs = pairs_config(*rows)
    planner = PlaylistSyncPlanner(
        sides.reads,
        FakeRegistry(sides.pc_entry, sides.phone_entry),
        FakeProvider(sides),
        to_playlist_sync_settings(config),
        pairs,
        directory_pairs=directory_pairs,
        plan_id_factory=lambda: PLAN_ID,
    )
    return planner, sides, pairs


def _directory_pairs() -> DirectoryPairs:
    return to_directory_pairs(
        DirectoryPairsConfig.model_validate(
            {
                "schema_version": 1,
                "pairs": [
                    {
                        "id": "music",
                        "slot": "music",
                        "paths": {"pc": r"C:\Music", "phone": "/storage/emulated/0/Music"},
                    }
                ],
            }
        )
    )


def run_plan(planner: PlaylistSyncPlanner, pair_id: str | None = None) -> FrozenPlaylistPlan:
    async def go() -> FrozenPlaylistPlan:
        preparation = await planner.prepare(DeviceId("pc"), DeviceId("phone"), pair_id)
        return await planner.plan(preparation)

    return asyncio.run(go())


def test_master_pc_mirrors_order_repeats_and_extinf_to_android() -> None:
    pc = b"#EXTM3U\n#EXTINF:1,One\nC:\\Music\\A.flac\nC:\\Music\\B.flac\nC:\\Music\\A.flac\n"
    phone = b"#EXTM3U\n/storage/emulated/0/Music/B.flac\n"
    planner, _sides, _pairs = build(
        pc=pc,
        phone=phone,
        pc_audio={PC_A: b"a", PC_B: b"b"},
        phone_audio={PH_A: b"a", PH_B: b"b"},
        pc_tracks=PC_TRACKS[:2],
        phone_tracks=PC_TRACKS[2:],
        rows=(pair_row(master="pc"),),
    )
    plan = run_plan(planner, "pair-1")
    assert plan.pairs[0].mode == "master"
    assert len(plan.writes) == 1
    write = plan.writes[0]
    assert write.target.location.raw_path == PH_PL
    assert write.output_utf8 == (
        "#EXTM3U\n#EXTINF:1,One\n/storage/emulated/0/Music/A.flac\n"
        "/storage/emulated/0/Music/B.flac\n/storage/emulated/0/Music/A.flac\n"
    )
    assert write.entries_before == 1
    assert write.entries_after == 3
    assert plan.pairs[0].left is not None
    assert plan.pairs[0].left.location.raw_path == PC_PL


def test_master_removal_empties_the_follower() -> None:
    pc = b"#EXTM3U\n"
    phone = b"#EXTM3U\n/storage/emulated/0/Music/A.flac\n"
    planner, _sides, _pairs = build(
        pc=pc,
        phone=phone,
        phone_audio={PH_A: b"a"},
        pc_tracks=(harness.make_track("pc", PC_B, b"b", track_id="pc-b"),),
        phone_tracks=PC_TRACKS[2:3],
        rows=(pair_row(master="pc"),),
    )
    plan = run_plan(planner, "pair-1")
    write = plan.writes[0]
    assert write.output_utf8 == "#EXTM3U\n"
    assert write.entries_after == 0
    assert write.merge_removed == 1
    assert write.duplicates_removed == 0


def test_master_android_leader_mirrors_to_windows() -> None:
    phone = b"#EXTM3U\n#EXTINF:2,Two\n/storage/emulated/0/Music/B.flac\n"
    pc = b"#EXTM3U\nC:\\Music\\A.flac\n"
    planner, _sides, _pairs = build(
        pc=pc,
        phone=phone,
        pc_audio={PC_A: b"a", PC_B: b"b"},
        phone_audio={PH_B: b"b"},
        pc_tracks=PC_TRACKS[:2],
        phone_tracks=PC_TRACKS[2:],
        rows=(pair_row(master="phone"),),
    )
    plan = run_plan(planner, "pair-1")
    assert plan.pairs[0].leader_device_id == DeviceId("phone")
    write = plan.writes[0]
    assert write.target.location.raw_path == PC_PL
    assert write.output_utf8 == "#EXTM3U\n#EXTINF:2,Two\nC:\\Music\\B.flac\n"


def test_all_mode_blocks_pair_when_inherited_master_is_out_of_scope() -> None:
    planner, _sides, _pairs = build(
        pc=b"#EXTM3U\nC:\\Music\\A.flac\n",
        phone=b"#EXTM3U\n/storage/emulated/0/Music/A.flac\n",
        pc_audio={PC_A: b"a"},
        phone_audio={PH_A: b"a"},
        pc_tracks=PC_TRACKS[:1],
        phone_tracks=PC_TRACKS[2:3],
        master="abc",
        rows=(pair_row(),),
    )
    plan = run_plan(planner, None)
    assert plan.writes == ()
    assert "leader_out_of_scope" in {issue.code for issue in plan.pairs[0].issues}


def test_pair_bidirectional_overrides_global_master() -> None:
    pc = b"#EXTM3U\nC:\\Music\\A.flac\nC:\\Music\\B.flac\n"
    phone = b"#EXTM3U\n/storage/emulated/0/Music/A.flac\n/storage/emulated/0/Music/B.flac\n"
    planner, _sides, _pairs = build(
        pc=pc,
        phone=phone,
        pc_audio={PC_A: b"a", PC_B: b"b"},
        phone_audio={PH_A: b"a", PH_B: b"b"},
        pc_tracks=PC_TRACKS[:2],
        phone_tracks=PC_TRACKS[2:],
        master="pc",
        rows=(pair_row(master="bidirectional"),),
    )
    plan = run_plan(planner, "pair-1")
    assert plan.pairs[0].mode == "bidirectional"
    assert plan.pairs[0].leader_device_id is None
    assert plan.pairs[0].blocking is False
    assert plan.writes == ()


def test_peer_mode_keeps_order_and_adds_only_extra_entries() -> None:
    pc = b"#EXTM3U\nC:\\Music\\A.flac\nC:\\Music\\B.flac\n"
    phone = b"#EXTM3U\n/storage/emulated/0/Music/B.flac\n/storage/emulated/0/Music/A.flac\n"
    planner, _sides, _pairs = build(
        pc=pc,
        phone=phone,
        pc_audio={PC_A: b"a", PC_B: b"b"},
        phone_audio={PH_A: b"a", PH_B: b"b"},
        pc_tracks=PC_TRACKS[:2],
        phone_tracks=PC_TRACKS[2:],
        rows=(pair_row(),),
    )
    plan = run_plan(planner, "pair-1")
    assert plan.pairs[0].blocking is False
    assert plan.writes == ()


def test_peer_mode_appends_symmetric_missing_entry() -> None:
    pc = b"#EXTM3U\nC:\\Music\\A.flac\nC:\\Music\\B.flac\n"
    phone = b"#EXTM3U\n/storage/emulated/0/Music/A.flac\n"
    planner, _sides, _pairs = build(
        pc=pc,
        phone=phone,
        pc_audio={PC_A: b"a", PC_B: b"b"},
        phone_audio={PH_A: b"a", PH_B: b"b"},
        pc_tracks=PC_TRACKS[:2],
        phone_tracks=PC_TRACKS[2:],
        rows=(pair_row(),),
    )
    plan = run_plan(planner, "pair-1")
    assert len(plan.writes) == 1
    write = plan.writes[0]
    assert write.target.location.raw_path == PH_PL
    assert write.output_utf8 == "#EXTM3U\n/storage/emulated/0/Music/A.flac\n/storage/emulated/0/Music/B.flac\n"


def test_peer_mode_never_propagates_deletions() -> None:
    pc = b"#EXTM3U\nC:\\Music\\A.flac\n"
    phone = b"#EXTM3U\n/storage/emulated/0/Music/A.flac\n/storage/emulated/0/Music/B.flac\n"
    planner, _sides, _pairs = build(
        pc=pc,
        phone=phone,
        pc_audio={PC_A: b"a", PC_B: b"b"},
        phone_audio={PH_A: b"a", PH_B: b"b"},
        pc_tracks=PC_TRACKS[:2],
        phone_tracks=PC_TRACKS[2:],
        rows=(pair_row(),),
    )
    plan = run_plan(planner, "pair-1")
    assert len(plan.writes) == 1
    write = plan.writes[0]
    assert write.target.location.raw_path == PC_PL
    assert "C:\\Music\\B.flac" in write.output_utf8


def test_all_mode_selects_enabled_eligible_pairs_and_unknown_id_is_rejected() -> None:
    planner, _sides, _pairs = build(
        pc=b"#EXTM3U\nC:\\Music\\A.flac\n",
        phone=b"#EXTM3U\n/storage/emulated/0/Music/A.flac\n",
        pc_audio={PC_A: b"a"},
        phone_audio={PH_A: b"a"},
        pc_tracks=PC_TRACKS[:1],
        phone_tracks=PC_TRACKS[2:3],
        rows=(
            pair_row(pair_id="a"),
            pair_row(
                pair_id="b",
                enabled=False,
                pc_path=r"C:\Music\Playlists\Other.m3u8",
                phone_path="/storage/emulated/0/Music/Playlists/Other.m3u8",
            ),
        ),
    )
    plan = run_plan(planner, None)
    assert [pair.pair_id for pair in plan.pairs] == ["a"]
    with pytest.raises(InvalidRequestError):
        run_plan(planner, "b")
    with pytest.raises(InvalidRequestError):
        run_plan(planner, "unknown")


def test_prepare_rejects_same_device_and_disabled_devices() -> None:
    planner, _sides, _pairs = build(pc=b"", phone=b"", rows=(pair_row(),))

    async def same_device() -> None:
        await planner.prepare(DeviceId("pc"), DeviceId("pc"), None)

    with pytest.raises(InvalidRequestError):
        asyncio.run(same_device())

    sides = harness.build_sides(pc_playlist=b"", phone_playlist=b"", pc_audio={}, phone_audio={})
    disabled = harness.make_entry("pc", enabled=False)
    planner2 = PlaylistSyncPlanner(
        sides.reads,
        FakeRegistry(disabled, sides.phone_entry),
        FakeProvider(sides),
        to_playlist_sync_settings(app_config()),
        pairs_config(pair_row()),
    )

    async def disabled_call() -> None:
        await planner2.prepare(DeviceId("pc"), DeviceId("phone"), None)

    with pytest.raises(DeviceDisabledError):
        asyncio.run(disabled_call())


def test_prepare_rejects_when_m3u8_is_not_enabled() -> None:
    planner, _sides, _pairs = build(pc=b"", phone=b"", rows=(pair_row(),), playlist_extensions=("m3u",))

    async def call() -> None:
        await planner.prepare(DeviceId("pc"), DeviceId("phone"), None)

    with pytest.raises(InvalidRequestError):
        asyncio.run(call())


def test_missing_playlist_blocks_the_pair_without_writes() -> None:
    planner, sides, _pairs = build(
        pc=b"#EXTM3U\nC:\\Music\\A.flac\n",
        phone=b"#EXTM3U\n/storage/emulated/0/Music/A.flac\n",
        pc_audio={PC_A: b"a"},
        phone_audio={PH_A: b"a"},
        pc_tracks=PC_TRACKS[:1],
        phone_tracks=PC_TRACKS[2:3],
        rows=(pair_row(master="pc"),),
    )
    sides.phone_transport.files.pop(PH_PL)
    plan = run_plan(planner, "pair-1")
    assert plan.writes == ()
    assert plan.pairs[0].right is None
    assert "playlist_missing" in {issue.code for issue in plan.pairs[0].issues}


def test_create_missing_restores_absent_follower_from_master() -> None:
    pc = b"#EXTM3U\n#EXTINF:1,One\nC:\\Music\\A.flac\n"
    planner, sides, _pairs = build(
        pc=pc,
        phone=b"",
        pc_audio={PC_A: b"a"},
        phone_audio={PH_A: b"a"},
        pc_tracks=PC_TRACKS[:1],
        phone_tracks=PC_TRACKS[2:3],
        rows=(pair_row(master="pc"),),
        create_missing=True,
    )
    sides.phone_transport.files.pop(PH_PL)
    plan = run_plan(planner, "pair-1")
    assert plan.pairs[0].blocking is False
    assert len(plan.writes) == 1
    write = plan.writes[0]
    assert write.kind.value == "create"
    assert write.target.location.raw_path == PH_PL
    assert write.target.root.raw == "/storage/emulated/0/Music"
    assert write.entries_before == 0
    assert write.merge_removed == 0
    assert write.output_utf8 == "#EXTM3U\n#EXTINF:1,One\n/storage/emulated/0/Music/A.flac\n"
    assert write.link is None
    assert plan.pairs[0].left is not None
    assert plan.pairs[0].right is None


def test_create_missing_incomplete_pair_links_the_new_ref() -> None:
    planner, sides, _pairs = build(
        pc=b"#EXTM3U\nC:\\Music\\A.flac\n",
        phone=b"",
        pc_audio={PC_A: b"a"},
        phone_audio={PH_A: b"a"},
        pc_tracks=PC_TRACKS[:1],
        phone_tracks=PC_TRACKS[2:3],
        rows=(pair_row(master="pc", phone_path=None),),
        create_missing=True,
        directory_pairs=_directory_pairs(),
    )
    sides.phone_transport.files.pop(PH_PL)
    plan = run_plan(planner, "pair-1")
    assert len(plan.writes) == 1
    write = plan.writes[0]
    assert write.kind.value == "create"
    assert write.link is not None
    assert write.link.expected is not None
    assert set(write.link.desired.refs) == {"pc", "phone"}
    assert write.link.desired.refs["phone"].path == PH_PL


def test_create_missing_publishes_a_valid_empty_header() -> None:
    planner, sides, _pairs = build(
        pc=b"#EXTM3U\n",
        phone=b"",
        pc_tracks=(),
        phone_tracks=(),
        rows=(pair_row(master="pc"),),
        create_missing=True,
    )
    sides.phone_transport.files.pop(PH_PL)
    plan = run_plan(planner, "pair-1")
    assert len(plan.writes) == 1
    write = plan.writes[0]
    assert write.output_utf8 == "#EXTM3U\n"
    assert write.entries_after == 0
    assert write.entries_before == 0


def test_explicit_empty_missing_scope_disables_cleanup() -> None:
    missing_pc = r"C:\Music\Missing.flac"
    planner, _sides, _pairs = build(
        pc=f"#EXTM3U\n{PC_A}\n{missing_pc}\n".encode(),
        phone=f"#EXTM3U\n{PH_A}\n".encode(),
        pc_audio={PC_A: b"a"},
        phone_audio={PH_A: b"a"},
        pc_tracks=PC_TRACKS[:1],
        phone_tracks=PC_TRACKS[2:3],
        rows=(pair_row(),),
        directory_pairs=_directory_pairs(),
    )

    async def go() -> FrozenPlaylistPlan:
        preparation = await planner.prepare(
            DeviceId("pc"),
            DeviceId("phone"),
            "pair-1",
            missing_entries_mode=MissingEntriesMode.REPORT,
        )
        return await planner.plan(preparation, missing_scope=())

    plan = asyncio.run(go())
    assert plan.writes == ()
    assert plan.pairs[0].blocking is True
    codes = {issue.code for issue in plan.pairs[0].issues}
    assert "entry_unresolved" in codes
    assert "missing_entry" not in codes


def test_both_absent_playlists_block_without_the_full_sync_flag() -> None:
    planner, sides, _pairs = build(
        pc=b"#EXTM3U\n",
        phone=b"#EXTM3U\n",
        rows=(pair_row(master="pc"),),
        create_missing=True,
    )
    sides.pc_transport.files.pop(PC_PL)
    sides.phone_transport.files.pop(PH_PL)
    plan = run_plan(planner, "pair-1")
    assert plan.writes == ()
    assert plan.pairs[0].blocking is True
    assert "playlist_missing" in {issue.code for issue in plan.pairs[0].issues}


def test_both_absent_playlists_are_informational_with_the_full_sync_flag() -> None:
    planner, sides, _pairs = build(
        pc=b"#EXTM3U\n",
        phone=b"#EXTM3U\n",
        rows=(pair_row(master="pc"),),
        create_missing=True,
    )
    sides.pc_transport.files.pop(PC_PL)
    sides.phone_transport.files.pop(PH_PL)

    async def go() -> FrozenPlaylistPlan:
        preparation = await planner.prepare(DeviceId("pc"), DeviceId("phone"), "pair-1")
        return await planner.plan(preparation, allow_missing_playlists=True)

    plan = asyncio.run(go())
    assert plan.writes == ()
    assert plan.pairs[0].blocking is False
    missing = [issue for issue in plan.pairs[0].issues if issue.code == "playlist_missing"]
    assert len(missing) == 2
    assert all(issue.blocking is False for issue in missing)


def test_create_missing_skips_when_only_the_follower_copy_exists() -> None:
    planner, sides, _pairs = build(
        pc=b"",
        phone=b"#EXTM3U\n/storage/emulated/0/Music/A.flac\n",
        phone_audio={PH_A: b"a"},
        pc_tracks=(harness.make_track("pc", PC_A, b"a", track_id="pc-a"),),
        phone_tracks=PC_TRACKS[2:3],
        rows=(pair_row(master="pc"),),
        create_missing=True,
    )
    sides.pc_transport.files.pop(PC_PL)
    plan = run_plan(planner, "pair-1")
    assert plan.writes == ()
    assert "playlist_create_wrong_direction" in {issue.code for issue in plan.pairs[0].issues}


def test_unresolved_reference_blocks_the_pair_with_the_line() -> None:
    planner, sides, _pairs = build(
        pc=b"#EXTM3U\nC:\\Music\\A.flac\n",
        phone=b"#EXTM3U\n/storage/emulated/0/Music/A.flac\n",
        pc_audio={PC_A: b"a"},
        phone_audio={PH_A: b"a"},
        pc_tracks=PC_TRACKS[:1],
        phone_tracks=PC_TRACKS[2:3],
        rows=(pair_row(),),
    )
    sides.uow.catalog.owners = {}
    plan = run_plan(planner, None)
    assert plan.writes == ()
    assert plan.pairs[0].left is None
    assert "entry_unresolved" in {issue.code for issue in plan.pairs[0].issues}
    unresolved = next(issue for issue in plan.pairs[0].issues if issue.code == "entry_unresolved")
    assert unresolved.line == 2


def test_duplicate_report_is_informational_and_keeps_all() -> None:
    pc = b"#EXTM3U\nC:\\Music\\A.flac\nC:\\Music\\A.flac\n"
    phone = b"#EXTM3U\n/storage/emulated/0/Music/A.flac\n"
    planner, _sides, _pairs = build(
        pc=pc,
        phone=phone,
        pc_audio={PC_A: b"a"},
        phone_audio={PH_A: b"a", PH_B: b"b"},
        pc_tracks=PC_TRACKS[:1],
        phone_tracks=PC_TRACKS[2:],
        duplicates="report",
        rows=(pair_row(master="pc"),),
    )
    plan = run_plan(planner, "pair-1")
    pair = plan.pairs[0]
    assert pair.duplicates
    assert all(duplicate.removed is False for duplicate in pair.duplicates)
    assert pair.duplicates[0].device_id == DeviceId("pc")
    assert pair.blocking is False
    write = plan.writes[0]
    assert write.duplicates_removed == 0
    assert write.entries_after == 2
    assert write.output_utf8.count("A.flac") == 2


def test_duplicate_remove_keeps_first_and_only_changes_bytes() -> None:
    pc = b"#EXTM3U\nC:\\Music\\A.flac\nC:\\Music\\B.flac\nC:\\Music\\A.flac\n"
    phone = b"#EXTM3U\n/storage/emulated/0/Music/A.flac\n/storage/emulated/0/Music/B.flac\n"
    planner, _sides, _pairs = build(
        pc=pc,
        phone=phone,
        pc_audio={PC_A: b"a", PC_B: b"b"},
        phone_audio={PH_A: b"a", PH_B: b"b"},
        pc_tracks=PC_TRACKS[:2],
        phone_tracks=PC_TRACKS[2:],
        rows=(pair_row(left_duplicates="remove", right_duplicates="remove"),),
    )
    plan = run_plan(planner, "pair-1")
    pair = plan.pairs[0]
    assert pair.left_duplicates == "remove"
    assert pair.right_duplicates == "remove"
    assert [duplicate.removed for duplicate in pair.duplicates] == [True, True]
    assert len(plan.writes) == 1
    write = plan.writes[0]
    assert write.target.location.raw_path == PC_PL
    assert write.output_utf8 == "#EXTM3U\nC:\\Music\\A.flac\nC:\\Music\\B.flac\n"


def test_duplicate_remove_blocks_when_hash_cannot_be_verified() -> None:
    pc = b"#EXTM3U\nC:\\Music\\A.flac\nC:\\Music\\B.flac\n"
    phone = b"#EXTM3U\n/storage/emulated/0/Music/A.flac\n"
    planner, sides, _pairs = build(
        pc=pc,
        phone=phone,
        pc_audio={PC_A: b"same", PC_B: b"same"},
        phone_audio={PH_A: b"same", PH_B: b"same"},
        pc_tracks=(
            harness.make_track("pc", PC_A, b"same", track_id="pc-a"),
            harness.make_track("pc", PC_B, b"same", track_id="pc-b"),
        ),
        phone_tracks=(
            harness.make_track("phone", PH_A, b"same", track_id="ph-a"),
            harness.make_track("phone", PH_B, b"same", track_id="ph-b"),
        ),
        rows=(pair_row(left_duplicates="remove"),),
    )
    sides.pc_transport.fail_slice = True
    plan = run_plan(planner, "pair-1")
    assert "duplicate_unverified" in {issue.code for issue in plan.pairs[0].issues}
    assert plan.writes == ()


def test_duplicate_report_partial_keeps_writes() -> None:
    pc = b"#EXTM3U\nC:\\Music\\A.flac\nC:\\Music\\B.flac\n"
    phone = b"#EXTM3U\n/storage/emulated/0/Music/A.flac\n"
    planner, sides, _pairs = build(
        pc=pc,
        phone=phone,
        pc_audio={PC_A: b"same", PC_B: b"same"},
        phone_audio={PH_A: b"same", PH_B: b"same"},
        pc_tracks=(
            harness.make_track("pc", PC_A, b"same", track_id="pc-a"),
            harness.make_track("pc", PC_B, b"same", track_id="pc-b"),
        ),
        phone_tracks=(
            harness.make_track("phone", PH_A, b"same", track_id="ph-a"),
            harness.make_track("phone", PH_B, b"same", track_id="ph-b"),
        ),
        duplicates="report",
        rows=(pair_row(master="pc"),),
    )
    sides.pc_transport.fail_slice = True
    plan = run_plan(planner, "pair-1")
    codes = {issue.code for issue in plan.pairs[0].issues}
    assert "duplicate_check_partial" in codes
    assert all(not issue.blocking for issue in plan.pairs[0].issues if issue.code == "duplicate_check_partial")
    assert len(plan.writes) == 1


def test_byte_identical_noop_plan_has_no_writes() -> None:
    pc = b"#EXTM3U\nC:\\Music\\A.flac\n"
    phone = b"#EXTM3U\n/storage/emulated/0/Music/A.flac\n"
    planner, _sides, _pairs = build(
        pc=pc,
        phone=phone,
        pc_audio={PC_A: b"a"},
        phone_audio={PH_A: b"a"},
        pc_tracks=PC_TRACKS[:1],
        phone_tracks=PC_TRACKS[2:3],
        rows=(pair_row(master="pc"),),
    )
    plan = run_plan(planner, "pair-1")
    assert plan.writes == ()
    assert len(plan.pairs) == 1


def test_empty_scope_seals_a_clean_plan() -> None:
    planner, _sides, _pairs = build(pc=b"", phone=b"", rows=())
    plan = run_plan(planner, None)
    assert plan.writes == ()
    assert plan.pairs == ()
    assert plan.plan_id == PLAN_ID
    assert plan.config_fingerprint


def test_partial_pair_failure_does_not_block_independent_clean_pair() -> None:
    planner, _sides, _pairs = build(
        pc=b"#EXTM3U\nC:\\Music\\A.flac\nC:\\Music\\B.flac\n",
        phone=b"#EXTM3U\n/storage/emulated/0/Music/A.flac\n",
        pc_audio={PC_A: b"a", PC_B: b"b"},
        phone_audio={PH_A: b"a", PH_B: b"b"},
        pc_tracks=PC_TRACKS[:2],
        phone_tracks=PC_TRACKS[2:],
        rows=(
            pair_row(pair_id="good", master="pc"),
            pair_row(
                pair_id="bad",
                master="pc",
                pc_path=r"C:\Music\Playlists\Missing.m3u8",
                phone_path="/storage/emulated/0/Music/Playlists/Missing.m3u8",
            ),
        ),
    )
    plan = run_plan(planner, None)
    assert [write.pair_id for write in plan.writes] == ["good"]
    bad = next(pair for pair in plan.pairs if pair.pair_id == "bad")
    assert bad.blocking is True
    assert "playlist_missing" in {issue.code for issue in bad.issues}


def test_alias_and_canonical_playlist_refs_collide() -> None:
    pc = b"#EXTM3U\nC:\\Music\\A.flac\n"
    phone = b"#EXTM3U\n/storage/emulated/0/Music/A.flac\n"
    planner, sides, _pairs = build(
        pc=pc,
        phone=phone,
        pc_audio={PC_A: b"a"},
        phone_audio={PH_A: b"a"},
        pc_tracks=PC_TRACKS[:1],
        phone_tracks=PC_TRACKS[2:3],
        rows=(
            pair_row(pair_id="alias", master="pc", phone_path="/sdcard/Music/Playlists/Mix.m3u8"),
            pair_row(
                pair_id="canonical",
                master="pc",
                pc_path=r"C:\Music\Playlists\Other.m3u8",
            ),
        ),
    )
    sides.phone_transport.files[PH_PL] = (phone, harness.NOW)
    sides.pc_transport.files[r"C:\Music\Playlists\Other.m3u8"] = (pc, harness.NOW)
    plan = run_plan(planner, None)
    assert plan.writes == ()
    for pair in plan.pairs:
        assert "target_collision" in {issue.code for issue in pair.issues}


def test_missing_entry_mode_is_part_of_the_plan_fingerprint() -> None:
    planner, _sides, _pairs = build(pc=b"#EXTM3U\n", phone=b"#EXTM3U\n", rows=())

    async def prepare(mode: MissingEntriesMode):
        return await planner.prepare(DeviceId("pc"), DeviceId("phone"), None, missing_entries_mode=mode)

    off = asyncio.run(prepare(MissingEntriesMode.OFF))
    report = asyncio.run(prepare(MissingEntriesMode.REPORT))
    remove = asyncio.run(prepare(MissingEntriesMode.REMOVE))
    assert off.missing_entries_mode is MissingEntriesMode.OFF
    assert len({off.config_fingerprint, report.config_fingerprint, remove.config_fingerprint}) == 3


def test_bom_and_crlf_are_preserved_when_the_sequence_is_unchanged() -> None:
    pc = b"#EXTM3U\nC:\\Music\\A.flac\n"
    phone = b"\xef\xbb\xbf#EXTM3U\r\n/storage/emulated/0/Music/A.flac\r\n"
    planner, _sides, _pairs = build(
        pc=pc,
        phone=phone,
        pc_audio={PC_A: b"a"},
        phone_audio={PH_A: b"a"},
        pc_tracks=PC_TRACKS[:1],
        phone_tracks=PC_TRACKS[2:3],
        rows=(pair_row(master="pc"),),
    )
    plan = run_plan(planner, "pair-1")
    assert plan.writes == ()


def test_unfinished_create_claim_blocks_the_pair() -> None:
    planner, _sides, _pairs = build(
        pc=claim_bytes("0123456789abcdef0123456789abcdef"),
        phone=b"#EXTM3U\n",
        rows=(pair_row(),),
    )
    plan = run_plan(planner, "pair-1")
    assert plan.writes == ()
    assert plan.pairs[0].blocking is True
    assert "playlist_create_claim_present" in {issue.code for issue in plan.pairs[0].issues}
