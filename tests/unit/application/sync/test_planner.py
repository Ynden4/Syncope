"""Planner scope tests: audio-only plans and target-slot diagnostics."""

from datetime import timedelta

import pytest

from factories.devices import make_android_device, make_root, make_windows_device
from factories.snapshots import DEFAULT_TAKEN_AT
from syncope.application.sync.service import SyncPlanner, SyncPlanningError
from syncope.domain.devices.models import Device
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.snapshots.models import DeviceSnapshot, TrackSnapshot
from syncope.domain.sync.models import SyncActionKind, SyncTopology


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
