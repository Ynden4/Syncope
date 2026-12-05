"""Planner scope tests: audio-only plans and target-slot diagnostics."""

from datetime import timedelta
from pathlib import PurePosixPath

import pytest

from factories.devices import make_android_device, make_root, make_windows_device
from factories.snapshots import DEFAULT_TAKEN_AT
from syncope.application.catalog_sync import SyncPlanner, plan_scope
from syncope.application.catalog_sync.errors import SyncPlanningError
from syncope.domain.devices.models import Device
from syncope.domain.devices.scan import ScanIssue, ScanIssueKind
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.snapshots.models import DeviceSnapshot, SnapshotResult, SnapshotScopeKind, TrackSnapshot
from syncope.domain.sync.models import FileStructureMode, ResolvedSyncScope, SyncActionKind, SyncSlotScope, SyncTopology


def _snapshot(device: Device, entries: tuple[TrackSnapshot, ...], *, complete: bool = True) -> DeviceSnapshot:
    return DeviceSnapshot(
        device_id=device.device_id,
        taken_at=DEFAULT_TAKEN_AT,
        entries=entries,
        kind=device.kind,
        scope=tuple(root.raw for root in device.roots),
        complete=complete,
    )


def _entry(device: Device, raw_path: str, *, size: int = 100, modified_at=DEFAULT_TAKEN_AT) -> TrackSnapshot:
    return TrackSnapshot(
        location=DeviceLocation(device_id=device.device_id, raw_path=raw_path),
        size=size,
        modified_at=modified_at,
    )


def _devices() -> tuple[Device, Device]:
    pc_music = make_root(r"C:\Music\MUSIC", "music")
    pc_playlists = make_root(r"C:\Music\Playlists", "playlists")
    phone_music = make_root("/storage/emulated/0/Music", "music")
    phone_playlists = make_root("/storage/emulated/0/Music/playlists", "playlists")
    pc = make_windows_device(roots=(pc_music, pc_playlists), target_root=pc_music)
    phone = make_android_device(roots=(phone_music, phone_playlists), target_root=phone_music)
    return pc, phone


def test_planner_ignores_non_audio_files_outside_the_target_slot() -> None:
    pc, phone = _devices()
    pc_snapshot = _snapshot(
        pc,
        (
            _entry(pc, r"C:\Music\MUSIC\Artist\song.mp3"),
            _entry(pc, r"C:\Music\Playlists\mix.m3u8", size=10),
        ),
    )
    phone_snapshot = _snapshot(
        phone,
        (
            _entry(
                phone,
                "/storage/emulated/0/Music/playlists/mix.m3u8",
                size=20,
                modified_at=DEFAULT_TAKEN_AT + timedelta(hours=1),
            ),
        ),
    )

    plan = SyncPlanner(
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        audio_extensions=("mp3",),
    ).plan(pc_snapshot, phone_snapshot, pc, phone)

    assert [action.kind for action in plan.actions] == [SyncActionKind.COPY]
    assert plan.actions[0].path.slot == "music"
    assert plan.conflicts == []


def test_target_location_error_names_the_device_and_its_target_slot() -> None:
    pc_music = make_root(r"C:\Music\MUSIC", "music")
    pc_books = make_root(r"C:\Music\Audiobooks", "audiobooks")
    phone_music = make_root("/storage/emulated/0/Music", "music")
    phone_books = make_root("/storage/emulated/0/Music/audiobooks", "audiobooks")
    pc = make_windows_device(roots=(pc_music, pc_books), target_root=pc_music)
    phone = make_android_device(roots=(phone_music, phone_books), target_root=phone_music)
    pc_snapshot = _snapshot(pc, (_entry(pc, r"C:\Music\Audiobooks\book.mp3"),))
    phone_snapshot = _snapshot(phone, ())

    with pytest.raises(SyncPlanningError, match=r"phone.*audiobooks.*music"):
        SyncPlanner(
            topology=SyncTopology.MASTER_PC,
            leader_device_id=pc.device_id,
            audio_extensions=("mp3",),
        ).plan(pc_snapshot, phone_snapshot, pc, phone)


def test_explicit_slot_scope_skips_other_slots() -> None:
    pc_music = make_root(r"C:\Music\MUSIC", "music")
    pc_books = make_root(r"C:\Music\Audiobooks", "audiobooks")
    phone_music = make_root("/storage/emulated/0/Music", "music")
    phone_books = make_root("/storage/emulated/0/Music/audiobooks", "audiobooks")
    pc = make_windows_device(roots=(pc_music, pc_books), target_root=pc_music)
    phone = make_android_device(roots=(phone_music, phone_books), target_root=phone_music)
    pc_snapshot = _snapshot(
        pc,
        (
            _entry(pc, r"C:\Music\MUSIC\song.mp3"),
            _entry(pc, r"C:\Music\Audiobooks\book.mp3"),
        ),
    )
    phone_snapshot = _snapshot(phone, ())

    plan = SyncPlanner(
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        audio_extensions=("mp3",),
    ).plan(pc_snapshot, phone_snapshot, pc, phone, scope_slot="music")

    assert plan.scope_slot == "music"
    assert [action.path.slot for action in plan.actions] == ["music"]


# --------------------------------------------------------------------------
# Scope-aware sealed planner (M3)


class _FakeTransport:
    """Read-only transport double: targeted observations and byte slices."""

    def __init__(self, device: Device, files: dict[str, tuple[bytes, object]]) -> None:
        self.device = device
        self.files = files
        self.unknown: set[str] = set()
        self.short_read = False
        self.removed = False
        self.observations: list[tuple[str, ...]] = []

    @property
    def device_id(self):
        return self.device.device_id

    async def take_snapshot_for(self, locations):
        requested = tuple(locations)
        self.observations.append(tuple(location.raw_path for location in requested))
        for location in requested:
            if location.raw_path in self.unknown:
                raise RuntimeError("unknown target")
        entries = tuple(
            TrackSnapshot(
                location=location,
                size=len(self.files[location.raw_path][0]),
                modified_at=self.files[location.raw_path][1],
            )
            for location in requested
            if location.raw_path in self.files
        )
        snapshot = DeviceSnapshot(
            device_id=self.device.device_id,
            taken_at=DEFAULT_TAKEN_AT,
            entries=entries,
            kind=self.device.kind,
            scope=tuple(location.raw_path for location in requested),
            scope_kind=SnapshotScopeKind.LOCATIONS,
            complete=True,
        )
        return SnapshotResult(snapshot=snapshot)

    async def read_slice(self, location, offset: int, size: int) -> bytes:
        if self.short_read:
            return b""
        data = self.files[location.raw_path][0]
        return data[offset : offset + size]


def _result(device: Device, entries: tuple[TrackSnapshot, ...], *, complete: bool = True) -> SnapshotResult:
    issues: tuple[ScanIssue, ...] = ()
    if not complete:
        issues = (ScanIssue("C:/Music", ScanIssueKind.ACCESS_DENIED, "denied"),)
    snapshot = DeviceSnapshot(
        device_id=device.device_id,
        taken_at=DEFAULT_TAKEN_AT,
        entries=entries,
        kind=device.kind,
        scope=tuple(root.raw for root in device.roots if root.slot == "music"),
        complete=complete,
    )
    return SnapshotResult(snapshot=snapshot, issues=issues)


def _scope(pc: Device, phone: Device) -> ResolvedSyncScope:
    pc_music = tuple(root for root in pc.roots if root.slot == "music")
    phone_music = tuple(root for root in phone.roots if root.slot == "music")
    return ResolvedSyncScope(
        mode="slot",
        slot="music",
        slots=(
            SyncSlotScope(
                slot="music",
                left_roots=pc_music,
                right_roots=phone_music,
                left_target=pc.target_root,
                right_target=phone.target_root,
            ),
        ),
    )


def _file(device: Device, raw: str, data: bytes = b"1234", modified_at=DEFAULT_TAKEN_AT) -> TrackSnapshot:
    return TrackSnapshot(location=DeviceLocation(device.device_id, raw), size=len(data), modified_at=modified_at)


async def test_master_pc_copies_only_to_android_and_previews_follower_only() -> None:
    pc, phone = _devices()
    left = _result(pc, (_file(pc, r"C:\Music\MUSIC\Artist\song.mp3"),))
    right = _result(phone, (_file(phone, "/storage/emulated/0/Music/Only/extra.mp3"),))
    pc_transport = _FakeTransport(pc, {r"C:\Music\MUSIC\Artist\song.mp3": (b"1234", DEFAULT_TAKEN_AT)})
    phone_transport = _FakeTransport(phone, {"/storage/emulated/0/Music/Only/extra.mp3": (b"1234", DEFAULT_TAKEN_AT)})

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )

    assert [action.source.device_id for action in plan.actions] == [pc.device_id]
    assert [preview.path.path.value for preview in plan.delete_previews] == [PurePosixPath("Only/extra.mp3")]
    assert plan.delete_previews[0].proof == "exact_locations"
    assert not hasattr(phone_transport, "remove")


async def test_master_android_copies_only_to_windows() -> None:
    pc, phone = _devices()
    left = _result(pc, ())
    right = _result(phone, (_file(phone, "/storage/emulated/0/Music/Artist/song.mp3"),))
    pc_transport = _FakeTransport(pc, {})
    phone_transport = _FakeTransport(phone, {"/storage/emulated/0/Music/Artist/song.mp3": (b"1234", DEFAULT_TAKEN_AT)})

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_ANDROID,
        leader_device_id=phone.device_id,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )

    assert [action.target.device_id for action in plan.actions] == [pc.device_id]
    assert plan.actions[0].target.raw_path == r"C:\Music\MUSIC\Artist\song.mp3"


async def test_bidirectional_copies_different_one_sided_paths_both_ways() -> None:
    pc, phone = _devices()
    left = _result(pc, (_file(pc, r"C:\Music\MUSIC\a.mp3"),))
    right = _result(phone, (_file(phone, "/storage/emulated/0/Music/b.mp3"),))
    pc_transport = _FakeTransport(pc, {r"C:\Music\MUSIC\a.mp3": (b"1234", DEFAULT_TAKEN_AT)})
    phone_transport = _FakeTransport(phone, {"/storage/emulated/0/Music/b.mp3": (b"1234", DEFAULT_TAKEN_AT)})

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.BIDIRECTIONAL,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )

    assert {action.source.device_id for action in plan.actions} == {pc.device_id, phone.device_id}
    assert plan.delete_previews == ()


async def test_windows_case_alias_is_a_conflict_not_a_copy() -> None:
    pc, phone = _devices()
    left = _result(pc, (_file(pc, r"C:\Music\MUSIC\Artist\Song.mp3"),))
    right = _result(phone, (_file(phone, "/storage/emulated/0/Music/Artist/song.mp3"),))
    pc_transport = _FakeTransport(pc, {r"C:\Music\MUSIC\Artist\Song.mp3": (b"1234", DEFAULT_TAKEN_AT)})
    phone_transport = _FakeTransport(phone, {"/storage/emulated/0/Music/Artist/song.mp3": (b"1234", DEFAULT_TAKEN_AT)})

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )

    assert plan.actions == ()
    assert [conflict.reason for conflict in plan.conflicts] == ["case_collision"]


async def test_flat_layout_matches_shared_basename_and_never_duplicates() -> None:
    pc, phone = _devices()
    left = _result(pc, (_file(pc, r"C:\Music\MUSIC\Artist\song.mp3"),))
    right = _result(phone, (_file(phone, "/storage/emulated/0/Music/song.mp3"),))
    pc_transport = _FakeTransport(pc, {r"C:\Music\MUSIC\Artist\song.mp3": (b"1234", DEFAULT_TAKEN_AT)})
    phone_transport = _FakeTransport(phone, {"/storage/emulated/0/Music/song.mp3": (b"1234", DEFAULT_TAKEN_AT)})

    first = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        structure_mode=FileStructureMode.FLAT,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )
    second = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        structure_mode=FileStructureMode.FLAT,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )

    assert first.actions == second.actions == ()
    assert first.delete_previews == second.delete_previews == ()


async def test_flat_duplicate_basename_on_one_side_is_a_collision() -> None:
    pc, phone = _devices()
    left = _result(
        pc,
        (
            _file(pc, r"C:\Music\MUSIC\Artist\song.mp3"),
            _file(pc, r"C:\Music\MUSIC\Other\song.mp3"),
        ),
    )
    right = _result(phone, ())
    pc_transport = _FakeTransport(
        pc,
        {
            r"C:\Music\MUSIC\Artist\song.mp3": (b"1234", DEFAULT_TAKEN_AT),
            r"C:\Music\MUSIC\Other\song.mp3": (b"1234", DEFAULT_TAKEN_AT),
        },
    )
    phone_transport = _FakeTransport(phone, {})

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        structure_mode=FileStructureMode.FLAT,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )

    assert plan.actions == ()
    assert {conflict.reason for conflict in plan.conflicts} == {"flat_collision"}


async def test_occupied_exact_target_is_a_conflict() -> None:
    pc, phone = _devices()
    left = _result(pc, (_file(pc, r"C:\Music\MUSIC\Artist\song.mp3"),))
    right = _result(phone, ())
    pc_transport = _FakeTransport(pc, {r"C:\Music\MUSIC\Artist\song.mp3": (b"1234", DEFAULT_TAKEN_AT)})
    phone_transport = _FakeTransport(
        phone, {"/storage/emulated/0/Music/Artist/song.mp3": (b"different", DEFAULT_TAKEN_AT)}
    )

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )

    assert plan.actions == ()
    assert [conflict.reason for conflict in plan.conflicts] == ["target_collision"]


async def test_unknown_target_observation_blocks_copy() -> None:
    pc, phone = _devices()
    left = _result(pc, (_file(pc, r"C:\Music\MUSIC\Artist\song.mp3"),))
    right = _result(phone, ())
    pc_transport = _FakeTransport(pc, {r"C:\Music\MUSIC\Artist\song.mp3": (b"1234", DEFAULT_TAKEN_AT)})
    phone_transport = _FakeTransport(phone, {})
    phone_transport.unknown.add("/storage/emulated/0/Music/Artist/song.mp3")

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )

    assert plan.actions == ()
    assert [conflict.reason for conflict in plan.conflicts] == ["target_unverified"]


async def test_partial_leader_targeted_absence_still_proves_preview() -> None:
    pc, phone = _devices()
    left = _result(pc, (), complete=False)
    right = _result(phone, (_file(phone, "/storage/emulated/0/Music/Only/extra.mp3"),))
    pc_transport = _FakeTransport(pc, {})
    phone_transport = _FakeTransport(phone, {"/storage/emulated/0/Music/Only/extra.mp3": (b"1234", DEFAULT_TAKEN_AT)})

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )

    assert [preview.proof for preview in plan.delete_previews] == ["exact_locations"]
    assert plan.conflicts == ()


async def test_unknown_leader_observation_blocks_preview() -> None:
    pc, phone = _devices()
    left = _result(pc, ())
    right = _result(phone, (_file(phone, "/storage/emulated/0/Music/Only/extra.mp3"),))
    pc_transport = _FakeTransport(pc, {})
    pc_transport.unknown.add(r"C:\Music\MUSIC\Only\extra.mp3")
    phone_transport = _FakeTransport(phone, {"/storage/emulated/0/Music/Only/extra.mp3": (b"1234", DEFAULT_TAKEN_AT)})

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )

    assert plan.delete_previews == ()
    assert [conflict.reason for conflict in plan.conflicts] == ["absence_unproven"]


async def test_differing_versions_are_never_rewritten() -> None:
    pc, phone = _devices()
    left = _result(pc, (_file(pc, r"C:\Music\MUSIC\Artist\song.mp3", b"aaaa"),))
    right = _result(phone, (_file(phone, "/storage/emulated/0/Music/Artist/song.mp3", b"bbbbb"),))
    pc_transport = _FakeTransport(pc, {r"C:\Music\MUSIC\Artist\song.mp3": (b"aaaa", DEFAULT_TAKEN_AT)})
    phone_transport = _FakeTransport(phone, {"/storage/emulated/0/Music/Artist/song.mp3": (b"bbbbb", DEFAULT_TAKEN_AT)})

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )

    assert plan.actions == ()
    assert plan.conflicts[0].reason == "occupied_target"
    assert plan.conflicts[0].resolution == "preferred_blocked"


async def test_metadata_match_is_not_a_copy_and_counts_are_reported() -> None:
    pc, phone = _devices()
    left = _result(pc, (_file(pc, r"C:\Music\MUSIC\Artist\song.mp3"),))
    right = _result(phone, (_file(phone, "/storage/emulated/0/Music/Artist/song.mp3"),))
    pc_transport = _FakeTransport(pc, {r"C:\Music\MUSIC\Artist\song.mp3": (b"1234", DEFAULT_TAKEN_AT)})
    phone_transport = _FakeTransport(phone, {"/storage/emulated/0/Music/Artist/song.mp3": (b"1234", DEFAULT_TAKEN_AT)})

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )

    assert plan.actions == ()
    assert plan.counts.metadata_match == 1
    assert plan.counts.content_match == 0


async def test_mirror_mismatch_blocks_the_canonical_path() -> None:
    pc_music = make_root(r"C:\Music\MUSIC", "music")
    pc_mirror = make_root(r"C:\Music\Backup", "music")
    phone_music = make_root("/storage/emulated/0/Music", "music")
    pc = make_windows_device(roots=(pc_music, pc_mirror), target_root=pc_music)
    phone = make_android_device(roots=(phone_music,), target_root=phone_music)
    left = _result(
        pc,
        (
            _file(pc, r"C:\Music\MUSIC\Artist\song.mp3", b"aaaa"),
            _file(pc, r"C:\Music\Backup\Artist\song.mp3", b"bbbb"),
        ),
    )
    right = _result(phone, ())
    pc_transport = _FakeTransport(
        pc,
        {
            r"C:\Music\MUSIC\Artist\song.mp3": (b"aaaa", DEFAULT_TAKEN_AT),
            r"C:\Music\Backup\Artist\song.mp3": (b"bbbb", DEFAULT_TAKEN_AT),
        },
    )
    phone_transport = _FakeTransport(phone, {})

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )

    assert plan.actions == ()
    assert [conflict.reason for conflict in plan.conflicts] == ["mirror_mismatch"]


async def test_flat_preview_uses_complete_recursive_names_proof() -> None:
    pc, phone = _devices()
    left = _result(pc, ())
    right = _result(phone, (_file(phone, "/storage/emulated/0/Music/Only/extra.mp3"),))
    pc_transport = _FakeTransport(pc, {})
    phone_transport = _FakeTransport(phone, {"/storage/emulated/0/Music/Only/extra.mp3": (b"1234", DEFAULT_TAKEN_AT)})

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        structure_mode=FileStructureMode.FLAT,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )

    assert [preview.proof for preview in plan.delete_previews] == ["recursive_names"]


async def test_flat_android_leader_without_flat_proof_never_previews() -> None:
    pc, phone = _devices()
    left = _result(pc, (_file(pc, r"C:\Music\MUSIC\Only\extra.mp3"),))
    right = _result(phone, ())
    pc_transport = _FakeTransport(pc, {r"C:\Music\MUSIC\Only\extra.mp3": (b"1234", DEFAULT_TAKEN_AT)})
    phone_transport = _FakeTransport(phone, {})

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_ANDROID,
        leader_device_id=phone.device_id,
        structure_mode=FileStructureMode.FLAT,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )

    assert plan.delete_previews == ()
    assert [conflict.reason for conflict in plan.conflicts] == ["absence_unproven"]
    assert [issue.code for issue in plan.issues] == ["flat_proof_unavailable"]


async def test_flat_android_leader_with_complete_proof_previews() -> None:
    pc, phone = _devices()
    left = _result(pc, (_file(pc, r"C:\Music\MUSIC\Only\extra.mp3"),))
    right = _result(phone, ())
    pc_transport = _FakeTransport(pc, {r"C:\Music\MUSIC\Only\extra.mp3": (b"1234", DEFAULT_TAKEN_AT)})
    phone_transport = _FakeTransport(phone, {})
    proof = _result(phone, ())

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_ANDROID,
        leader_device_id=phone.device_id,
        structure_mode=FileStructureMode.FLAT,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
        flat_proofs={phone.device_id: proof},
    )

    assert [preview.proof for preview in plan.delete_previews] == ["recursive_names"]


async def test_local_conflict_does_not_block_an_independent_copy() -> None:
    pc, phone = _devices()
    left = _result(
        pc,
        (
            _file(pc, r"C:\Music\MUSIC\Artist\bad.mp3", b"aaaa"),
            _file(pc, r"C:\Music\MUSIC\Artist\good.mp3", b"1234"),
        ),
    )
    right = _result(phone, (_file(phone, "/storage/emulated/0/Music/Artist/bad.mp3", b"bbbbb"),))
    pc_transport = _FakeTransport(
        pc,
        {
            r"C:\Music\MUSIC\Artist\bad.mp3": (b"aaaa", DEFAULT_TAKEN_AT),
            r"C:\Music\MUSIC\Artist\good.mp3": (b"1234", DEFAULT_TAKEN_AT),
        },
    )
    phone_transport = _FakeTransport(phone, {"/storage/emulated/0/Music/Artist/bad.mp3": (b"bbbbb", DEFAULT_TAKEN_AT)})

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )

    assert [action.path.path.value for action in plan.actions] == [PurePosixPath("Artist/good.mp3")]
    assert [(conflict.path.path.value, conflict.reason) for conflict in plan.conflicts] == [
        (PurePosixPath("Artist/bad.mp3"), "occupied_target")
    ]


async def test_flat_target_collision_blocks_only_its_component() -> None:
    pc, phone = _devices()
    left = _result(
        pc,
        (
            _file(pc, r"C:\Music\MUSIC\A\song.mp3"),
            _file(pc, r"C:\Music\MUSIC\B\song.mp3"),
            _file(pc, r"C:\Music\MUSIC\C\other.mp3"),
        ),
    )
    right = _result(phone, ())
    pc_transport = _FakeTransport(
        pc,
        {
            r"C:\Music\MUSIC\A\song.mp3": (b"1234", DEFAULT_TAKEN_AT),
            r"C:\Music\MUSIC\B\song.mp3": (b"1234", DEFAULT_TAKEN_AT),
            r"C:\Music\MUSIC\C\other.mp3": (b"1234", DEFAULT_TAKEN_AT),
        },
    )
    phone_transport = _FakeTransport(phone, {})

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        structure_mode=FileStructureMode.FLAT,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )

    assert [action.path.path.value for action in plan.actions] == [PurePosixPath("C/other.mp3")]
    assert {conflict.reason for conflict in plan.conflicts} == {"flat_collision"}


async def test_windows_case_conflict_does_not_block_an_unrelated_copy() -> None:
    pc, phone = _devices()
    left = _result(
        pc,
        (
            _file(pc, r"C:\Music\MUSIC\Artist\Song.mp3"),
            _file(pc, r"C:\Music\MUSIC\Other\keep.mp3"),
        ),
    )
    right = _result(phone, (_file(phone, "/storage/emulated/0/Music/Artist/song.mp3"),))
    pc_transport = _FakeTransport(
        pc,
        {
            r"C:\Music\MUSIC\Artist\Song.mp3": (b"1234", DEFAULT_TAKEN_AT),
            r"C:\Music\MUSIC\Other\keep.mp3": (b"1234", DEFAULT_TAKEN_AT),
        },
    )
    phone_transport = _FakeTransport(phone, {"/storage/emulated/0/Music/Artist/song.mp3": (b"1234", DEFAULT_TAKEN_AT)})

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )

    assert [action.path.path.value for action in plan.actions] == [PurePosixPath("Other/keep.mp3")]
    assert {conflict.reason for conflict in plan.conflicts} == {"case_collision"}


async def test_invalid_snapshot_coverage_is_a_global_blocker_not_a_crash() -> None:
    pc, phone = _devices()
    wrong_scope = (r"C:\Wrong",)
    snapshot = DeviceSnapshot(
        device_id=pc.device_id,
        taken_at=DEFAULT_TAKEN_AT,
        entries=(),
        kind=pc.kind,
        scope=wrong_scope,
        complete=True,
    )
    left = SnapshotResult(snapshot=snapshot)
    right = _result(phone, ())

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        audio_extensions=frozenset({"mp3"}),
    )

    assert plan.actions == ()
    assert [(blocker.code, blocker.slot) for blocker in plan.blockers] == [("invalid_coverage", "music")]
    assert plan.observations_complete is False
    assert "invalid_coverage" in {issue.code for issue in plan.issues}


async def test_flat_proof_positive_entries_are_merged_into_the_inventory() -> None:
    pc, phone = _devices()
    left = _result(pc, ())
    right = _result(phone, ())
    pc_transport = _FakeTransport(pc, {r"C:\Music\MUSIC\Only\proof.mp3": (b"1234", DEFAULT_TAKEN_AT)})
    phone_transport = _FakeTransport(phone, {})
    proof = SnapshotResult(
        snapshot=DeviceSnapshot(
            device_id=pc.device_id,
            taken_at=DEFAULT_TAKEN_AT,
            entries=(_file(pc, r"C:\Music\MUSIC\Only\proof.mp3"),),
            kind=pc.kind,
            scope=tuple(root.raw for root in pc.roots),
            complete=True,
        )
    )

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        structure_mode=FileStructureMode.FLAT,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
        flat_proofs={pc.device_id: proof},
    )

    assert [action.path.path.value for action in plan.actions] == [PurePosixPath("Only/proof.mp3")]
    assert plan.actions[0].target.raw_path == "/storage/emulated/0/Music/proof.mp3"


async def test_one_sided_slot_is_missing_peer_scope() -> None:
    pc, phone = _devices()
    phone_music = tuple(root for root in phone.roots if root.slot == "music")
    scope = ResolvedSyncScope(
        mode="slot",
        slot="music",
        slots=(
            SyncSlotScope(
                slot="music",
                left_roots=(),
                right_roots=phone_music,
                left_target=None,
                right_target=phone.target_root,
            ),
        ),
    )
    plan = await plan_scope(
        _result(pc, ()),
        _result(phone, (_file(phone, "/storage/emulated/0/Music/a.mp3"),)),
        pc,
        phone,
        scope,
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        audio_extensions=frozenset({"mp3"}),
    )
    assert [(conflict.path.path.value, conflict.reason) for conflict in plan.conflicts] == [
        (PurePosixPath("."), "missing_peer_scope")
    ]


async def test_ambiguous_target_root_is_missing_target_root() -> None:
    pc, phone = _devices()
    left_root = tuple(root for root in pc.roots if root.slot == "music")
    right_root = tuple(root for root in phone.roots if root.slot == "music")
    scope = ResolvedSyncScope(
        mode="slot",
        slot="music",
        slots=(
            SyncSlotScope(
                slot="music",
                left_roots=left_root,
                right_roots=right_root,
                left_target=None,
                right_target=phone.target_root,
            ),
        ),
    )
    pc_transport = _FakeTransport(pc, {})
    phone_transport = _FakeTransport(phone, {"/storage/emulated/0/Music/a.mp3": (b"1234", DEFAULT_TAKEN_AT)})
    plan = await plan_scope(
        _result(pc, ()),
        _result(phone, (_file(phone, "/storage/emulated/0/Music/a.mp3"),)),
        pc,
        phone,
        scope,
        topology=SyncTopology.BIDIRECTIONAL,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
    )
    assert [conflict.reason for conflict in plan.conflicts] == ["missing_target_root"]


async def test_complete_flat_proof_suppresses_main_listing_issues() -> None:
    pc, phone = _devices()
    left = _result(pc, (), complete=False)
    right = _result(phone, ())
    pc_transport = _FakeTransport(pc, {r"C:\Music\MUSIC\Only\proof.mp3": (b"1234", DEFAULT_TAKEN_AT)})
    phone_transport = _FakeTransport(phone, {})
    proof = SnapshotResult(
        snapshot=DeviceSnapshot(
            device_id=pc.device_id,
            taken_at=DEFAULT_TAKEN_AT,
            entries=(_file(pc, r"C:\Music\MUSIC\Only\proof.mp3"),),
            kind=pc.kind,
            scope=tuple(root.raw for root in pc.roots),
            complete=True,
        )
    )

    plan = await plan_scope(
        left,
        right,
        pc,
        phone,
        _scope(pc, phone),
        topology=SyncTopology.MASTER_PC,
        leader_device_id=pc.device_id,
        structure_mode=FileStructureMode.FLAT,
        audio_extensions=frozenset({"mp3"}),
        transports={pc.device_id: pc_transport, phone.device_id: phone_transport},
        flat_proofs={pc.device_id: proof},
    )

    assert [action.path.path.value for action in plan.actions] == [PurePosixPath("Only/proof.mp3")]
    assert plan.issues == ()
    assert plan.observations_complete is True
