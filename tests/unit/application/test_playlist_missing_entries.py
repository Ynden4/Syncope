"""Missing-entry scope mapping and playlist cleanup modes."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

from factories.application import make_entry
from factories.playlist_sync import NOW, build_sides, make_track
from syncope.application.dto.devices import DeviceEntry
from syncope.application.evidence import TransportEvidenceReader
from syncope.application.playlists.sync.missing import (
    MissingEntriesPolicy,
    MissingEntryDecision,
    MissingScope,
    MissingSide,
)
from syncope.application.playlists.sync.planner import PlaylistSyncPlanner
from syncope.application.settings.pairs import DirectoryPairs
from syncope.config.converters import to_directory_pairs, to_playlist_sync_settings
from syncope.config.models import AppConfig, MissingEntriesMode
from syncope.config.pairs import DirectoryPairsConfig, PlaylistPairsConfig
from syncope.domain.devices.models import DeviceId, DeviceKind, DeviceRoot
from syncope.domain.paths.models import DeviceLocation

PLAN_ID = UUID(bytes=bytes(16), version=4).hex

PC_ROOT = DeviceRoot(r"C:\Music", "music")
PH_ROOT = DeviceRoot("/storage/emulated/0/Music", "music")
PC_PL = r"C:\Music\Playlists\Mix.m3u8"
PH_PL = "/storage/emulated/0/Music/Playlists/Mix.m3u8"
PC_A = r"C:\Music\A.flac"
PH_A = "/storage/emulated/0/Music/A.flac"
PC_MISSING = r"C:\Music\Missing.flac"
PH_MISSING = "/storage/emulated/0/Music/Missing.flac"


def _device(device_id: str = "pc", *, roots: tuple[DeviceRoot, ...] | None = None) -> DeviceEntry:
    kind = DeviceKind.WINDOWS if device_id == "pc" else DeviceKind.ANDROID
    return make_entry(device_id, kind=kind, roots=roots or ((PC_ROOT,) if device_id == "pc" else (PH_ROOT,)))


def _transport(entry: DeviceEntry, files: dict[str, tuple[bytes, Any]] | None = None):
    from factories.playlist_sync import FakeTransport

    return FakeTransport(entry.device, files or {})


def _scope(
    *,
    slot: str = "music",
    pc_entry: DeviceEntry,
    phone_entry: DeviceEntry,
    pc_transport: Any,
    phone_transport: Any,
    pc_roots: tuple[DeviceRoot, ...] = (PC_ROOT,),
    phone_roots: tuple[DeviceRoot, ...] = (PH_ROOT,),
) -> MissingScope:
    return MissingScope(
        slot=slot,
        left=tuple(MissingSide(pc_entry, pc_transport, root) for root in pc_roots),
        right=tuple(MissingSide(phone_entry, phone_transport, root) for root in phone_roots),
    )


def _policy(mode: MissingEntriesMode, *scopes: MissingScope) -> MissingEntriesPolicy:
    return MissingEntriesPolicy(mode, scopes, TransportEvidenceReader())


def _location(device_id: str, raw: str) -> DeviceLocation:
    return DeviceLocation(DeviceId(device_id), raw)


def test_path_outside_configured_scope_is_kept() -> None:
    pc = _device()
    phone = _device("phone", roots=(PH_ROOT,))
    policy = _policy(
        MissingEntriesMode.REMOVE,
        _scope(
            pc_entry=pc,
            phone_entry=phone,
            pc_transport=_transport(pc),
            phone_transport=_transport(phone),
        ),
    )
    assert asyncio.run(policy.decide(_location("pc", r"D:\Outside\A.flac"))) is MissingEntryDecision.KEEP


def test_nested_roots_inside_one_scope_are_ambiguous() -> None:
    nested = DeviceRoot(r"C:\Music\Sub", "music")
    pc = _device(roots=(PC_ROOT, nested))
    phone = _device("phone", roots=(PH_ROOT,))
    policy = _policy(
        MissingEntriesMode.REMOVE,
        _scope(
            pc_entry=pc,
            phone_entry=phone,
            pc_transport=_transport(pc),
            phone_transport=_transport(phone),
            pc_roots=(PC_ROOT, nested),
        ),
    )
    assert asyncio.run(policy.decide(_location("pc", r"C:\Music\Sub\A.flac"))) is MissingEntryDecision.KEEP


def test_matching_scopes_of_different_slots_are_ambiguous() -> None:
    extra_pc = DeviceRoot(r"C:\Music\Extras", "extra")
    extra_phone = DeviceRoot("/storage/emulated/0/Music/Extras", "extra")
    pc = _device(roots=(PC_ROOT, extra_pc))
    phone = _device("phone", roots=(PH_ROOT, extra_phone))
    policy = _policy(
        MissingEntriesMode.REMOVE,
        _scope(
            pc_entry=pc,
            phone_entry=phone,
            pc_transport=_transport(pc),
            phone_transport=_transport(phone),
        ),
        _scope(
            slot="extra",
            pc_entry=pc,
            phone_entry=phone,
            pc_transport=_transport(pc),
            phone_transport=_transport(phone),
            pc_roots=(extra_pc,),
            phone_roots=(extra_phone,),
        ),
    )
    assert asyncio.run(policy.decide(_location("pc", r"C:\Music\Extras\A.flac"))) is MissingEntryDecision.KEEP


def test_any_mirrored_peer_root_keeps_the_line() -> None:
    downloads = DeviceRoot("/storage/emulated/0/Downloads", "music")
    pc = _device()
    phone = _device("phone", roots=(PH_ROOT, downloads))
    pc_transport = _transport(pc)
    phone_transport = _transport(phone, {"/storage/emulated/0/Downloads/A.flac": (b"a", NOW)})
    policy = _policy(
        MissingEntriesMode.REMOVE,
        _scope(
            pc_entry=pc,
            phone_entry=phone,
            pc_transport=pc_transport,
            phone_transport=phone_transport,
            phone_roots=(PH_ROOT, downloads),
        ),
    )
    assert asyncio.run(policy.decide(_location("pc", PC_A))) is MissingEntryDecision.KEEP


def test_missing_peer_roots_fall_through_to_the_mode() -> None:
    downloads = DeviceRoot("/storage/emulated/0/Downloads", "music")
    pc = _device()
    phone = _device("phone", roots=(PH_ROOT, downloads))
    policy = _policy(
        MissingEntriesMode.REMOVE,
        _scope(
            pc_entry=pc,
            phone_entry=phone,
            pc_transport=_transport(pc),
            phone_transport=_transport(phone),
            phone_roots=(PH_ROOT, downloads),
        ),
    )
    assert asyncio.run(policy.decide(_location("pc", PC_A))) is MissingEntryDecision.REMOVE


def test_observation_error_keeps_the_line_and_is_not_cached() -> None:
    from factories.playlist_sync import FakeTransport

    class RaisingTransport(FakeTransport):
        def __init__(self, device: Any) -> None:
            super().__init__(device, {})
            self.calls = 0

        async def take_snapshot_for(self, locations):
            self.calls += 1
            raise RuntimeError("transport unavailable")

    pc = _device()
    phone = _device("phone", roots=(PH_ROOT,))
    failing = RaisingTransport(pc.device)
    policy = _policy(
        MissingEntriesMode.REMOVE,
        _scope(
            pc_entry=pc,
            phone_entry=phone,
            pc_transport=failing,
            phone_transport=_transport(phone),
        ),
    )
    assert asyncio.run(policy.decide(_location("pc", PC_A))) is MissingEntryDecision.KEEP
    assert asyncio.run(policy.decide(_location("pc", PC_A))) is MissingEntryDecision.KEEP
    assert failing.calls == 2


def _app_config(*, missing_entries: str = "off") -> AppConfig:
    return AppConfig.model_validate(
        {
            "schema_version": 1,
            "devices": {
                "master": "bidirectional",
                "items": [
                    {"id": "pc", "kind": "windows", "name": "PC"},
                    {"id": "phone", "kind": "android", "name": "Phone", "serial": "s"},
                ],
            },
            "playlists": {"missing_entries": missing_entries},
        }
    )


def _directory_pairs() -> DirectoryPairs:
    return to_directory_pairs(
        DirectoryPairsConfig.model_validate(
            {
                "schema_version": 1,
                "pairs": [
                    {
                        "id": "music",
                        "slot": "music",
                        "paths": {"pc": PC_ROOT.raw, "phone": PH_ROOT.raw},
                        "roles": {"pc": ["tracks"], "phone": ["tracks"]},
                    }
                ],
            }
        )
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
                    "master": None,
                    "refs": {
                        "pc": {"path": PC_PL, "name": "Mix"},
                        "phone": {"path": PH_PL, "name": "Mix"},
                    },
                }
            ],
        }
    )


class _Registry:
    def __init__(self, *entries: DeviceEntry) -> None:
        self.entries = {entry.device_id.value: entry for entry in entries}

    def get(self, device_id: DeviceId) -> DeviceEntry:
        return self.entries[device_id.value]


class _Lease:
    def __init__(self, transport: Any) -> None:
        self.device = transport

    async def aclose(self) -> None:
        return None


class _Provider:
    def __init__(self, sides: Any) -> None:
        self.sides = sides

    def unavailable_reason(self, entry: DeviceEntry) -> str | None:
        del entry
        return None

    async def acquire(self, entry: DeviceEntry) -> _Lease:
        transport = self.sides.pc_transport if entry.device_id.value == "pc" else self.sides.phone_transport
        return _Lease(transport)


def _planner(*, mode: str, pc: bytes, phone: bytes, pc_audio=None, phone_audio=None, pc_tracks=(), phone_tracks=()):
    sides = build_sides(
        pc_playlist=pc,
        phone_playlist=phone,
        pc_audio=pc_audio or {},
        phone_audio=phone_audio or {},
        pc_tracks=pc_tracks,
        phone_tracks=phone_tracks,
    )
    planner = PlaylistSyncPlanner(
        sides.reads,
        _Registry(sides.pc_entry, sides.phone_entry),
        _Provider(sides),
        to_playlist_sync_settings(_app_config(missing_entries=mode)),
        _pairs(),
        directory_pairs=_directory_pairs(),
        plan_id_factory=lambda: PLAN_ID,
    )
    return planner, sides


def _run(planner: PlaylistSyncPlanner):
    async def go():
        preparation = await planner.prepare(DeviceId("pc"), DeviceId("phone"), "pair-1")
        return await planner.plan(preparation)

    return asyncio.run(go())


def _tracks():
    return (
        make_track("pc", PC_A, b"a", track_id="pc-a"),
        make_track("phone", PH_A, b"a", track_id="ph-a"),
    )


def test_off_keeps_the_current_blocking_behavior() -> None:
    pc = f"#EXTM3U\n{PC_A}\n{PC_MISSING}\n".encode()
    phone = f"#EXTM3U\n{PH_A}\n{PH_MISSING}\n".encode()
    planner, _sides = _planner(
        mode="off",
        pc=pc,
        phone=phone,
        pc_audio={PC_A: b"a"},
        phone_audio={PH_A: b"a"},
        pc_tracks=_tracks()[:1],
        phone_tracks=_tracks()[1:],
    )
    plan = _run(planner)
    assert plan.writes == ()
    assert plan.pairs[0].blocking is True
    assert "entry_unresolved" in {issue.code for issue in plan.pairs[0].issues}


def test_report_is_informational_and_plans_no_writes() -> None:
    pc = f"#EXTM3U\n{PC_A}\n{PC_MISSING}\n".encode()
    phone = f"#EXTM3U\n{PH_A}\n{PH_MISSING}\n".encode()
    planner, _sides = _planner(
        mode="report",
        pc=pc,
        phone=phone,
        pc_audio={PC_A: b"a"},
        phone_audio={PH_A: b"a"},
        pc_tracks=_tracks()[:1],
        phone_tracks=_tracks()[1:],
    )
    plan = _run(planner)
    assert plan.writes == ()
    assert plan.pairs[0].blocking is False
    missing = [issue for issue in plan.pairs[0].issues if issue.code == "missing_entry"]
    assert missing
    assert all(issue.blocking is False for issue in missing)


def test_remove_rewrites_the_playlist_without_the_missing_line() -> None:
    pc = f"#EXTM3U\n{PC_A}\n{PC_MISSING}\n".encode()
    phone = f"#EXTM3U\n{PH_A}\n{PH_MISSING}\n".encode()
    planner, _sides = _planner(
        mode="remove",
        pc=pc,
        phone=phone,
        pc_audio={PC_A: b"a"},
        phone_audio={PH_A: b"a"},
        pc_tracks=_tracks()[:1],
        phone_tracks=_tracks()[1:],
    )
    plan = _run(planner)
    assert plan.pairs[0].blocking is False
    assert len(plan.writes) == 2
    outputs = {write.target.location.raw_path: write.output_utf8 for write in plan.writes}
    assert outputs[PC_PL] == f"#EXTM3U\n{PC_A}\n"
    assert outputs[PH_PL] == f"#EXTM3U\n{PH_A}\n"
    assert all(write.entries_before == 2 for write in plan.writes)
    assert all(write.merge_removed == 1 for write in plan.writes)


def test_remove_leaves_a_valid_empty_header_when_all_lines_are_gone() -> None:
    pc = f"#EXTM3U\n{PC_MISSING}\n".encode()
    phone = f"#EXTM3U\n{PH_MISSING}\n".encode()
    planner, _sides = _planner(mode="remove", pc=pc, phone=phone)
    plan = _run(planner)
    assert len(plan.writes) == 2
    for write in plan.writes:
        assert write.output_utf8 == "#EXTM3U\n"
        assert write.entries_after == 0
        assert write.entries_before == 1


def test_one_live_side_preserves_the_absence_error() -> None:
    pc = f"#EXTM3U\n{PC_MISSING}\n".encode()
    phone = b"#EXTM3U\n"
    planner, _sides = _planner(
        mode="remove",
        pc=pc,
        phone=phone,
        phone_audio={PH_MISSING: b"x"},
    )
    plan = _run(planner)
    assert plan.writes == ()
    codes = {issue.code for issue in plan.pairs[0].issues}
    assert "entry_unresolved" in codes
    assert "missing_entry" not in codes


def test_playlist_fingerprint_changes_with_the_missing_entry_mode() -> None:
    planner, _sides = _planner(mode="off", pc=b"#EXTM3U\n", phone=b"#EXTM3U\n")

    async def prepare(mode: MissingEntriesMode):
        return await planner.prepare(
            DeviceId("pc"),
            DeviceId("phone"),
            "pair-1",
            missing_entries_mode=mode,
        )

    off = asyncio.run(prepare(MissingEntriesMode.OFF))
    report = asyncio.run(prepare(MissingEntriesMode.REPORT))
    remove = asyncio.run(prepare(MissingEntriesMode.REMOVE))
    assert off.missing_entries_mode is MissingEntriesMode.OFF
    assert len({off.config_fingerprint, report.config_fingerprint, remove.config_fingerprint}) == 3


def test_off_mode_keeps_lines_without_probing() -> None:
    from factories.playlist_sync import FakeTransport

    class CountingTransport(FakeTransport):
        def __init__(self, device: Any) -> None:
            super().__init__(device, {})
            self.calls = 0

        async def take_snapshot_for(self, locations):
            self.calls += 1
            return await super().take_snapshot_for(locations)

    pc = _device()
    phone = _device("phone", roots=(PH_ROOT,))
    pc_transport = CountingTransport(pc.device)
    policy = _policy(
        MissingEntriesMode.OFF,
        _scope(
            pc_entry=pc,
            phone_entry=phone,
            pc_transport=pc_transport,
            phone_transport=_transport(phone),
        ),
    )
    assert asyncio.run(policy.decide(_location("pc", PC_MISSING))) is MissingEntryDecision.KEEP
    assert pc_transport.calls == 0
