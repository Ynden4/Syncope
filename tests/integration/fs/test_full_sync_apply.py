"""Real Windows filesystem execution of full-sync unlinks."""

from __future__ import annotations

import hashlib
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from factories.application import make_entry
from syncope.application.deletion.models import DeletionStepState
from syncope.application.full_sync.deletion_executor import FullSyncDeletionExecutor
from syncope.application.full_sync.models import (
    FullSyncActionKind,
    FullSyncDeletionPlan,
    FullSyncUnlink,
)
from syncope.config.models import ScopePolicy
from syncope.domain.devices.models import DeviceRoot
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.sync.models import SyncTopology
from syncope.domain.tracks.models import TrackId
from syncope.infra.fs.windows_device import WindowsDevice

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows adapter integration test")


def _entry(device_id: str, root: Path):
    return make_entry(device_id, roots=(DeviceRoot(raw=str(root), slot="music"),))


def _precondition(path: Path) -> FilePrecondition:
    stat = path.stat()
    return FilePrecondition(size=stat.st_size, modified_at=datetime.fromtimestamp(stat.st_mtime, UTC))


async def test_full_sync_unlinks_exact_audio_file(tmp_path: Path) -> None:
    pc_root = tmp_path / "pc"
    phone_root = tmp_path / "phone"
    pc_root.mkdir()
    phone_root.mkdir()
    target_path = phone_root / "A.flac"
    target_path.write_bytes(b"data")
    pc_entry = _entry("pc", pc_root)
    phone_entry = _entry("phone", phone_root)
    pc_transport = WindowsDevice(pc_entry.device)
    phone_transport = WindowsDevice(phone_entry.device)
    from syncope.application.evidence import TransportEvidenceReader

    target = DeviceLocation(phone_entry.device_id, str(target_path))
    fact = (await TransportEvidenceReader().observe(phone_transport, phone_entry.device, (target,)))[0]
    assert fact is not None
    from syncope.application.deletion.models import DeletionTarget

    plan = FullSyncDeletionPlan(
        topology=SyncTopology.MASTER_PC,
        scope_policy=ScopePolicy.DEVICE,
        unlinks=(
            FullSyncUnlink(
                track_id=TrackId("track-1"),
                target=DeletionTarget(
                    location=target,
                    expected=FilePrecondition(size=fact.size, modified_at=fact.modified_at),
                    sha256=hashlib.sha256(b"data").hexdigest(),
                ),
            ),
        ),
        playlist_purges=(),
        catalog_delete_track_ids=(),
        preserved_tracks=(),
        warnings=(),
        config_fingerprint="9" * 64,
    )
    executor = FullSyncDeletionExecutor(
        {
            pc_entry.device_id: (pc_entry, pc_transport),
            phone_entry.device_id: (phone_entry, phone_transport),
        }
    )
    actions: list[tuple[FullSyncActionKind, int, DeletionStepState]] = []

    async def on_action(kind, index, outcome):
        actions.append((kind, index, outcome.state))

    report = await executor.execute(plan, on_action=on_action)
    assert report.ok
    assert not target_path.exists()
    assert actions == [
        (FullSyncActionKind.AUDIO_UNLINK, 0, DeletionStepState.RUNNING),
        (FullSyncActionKind.AUDIO_UNLINK, 0, DeletionStepState.DONE),
    ]


def _with_playlist_delete(plan: FullSyncDeletionPlan, target, *, cleanup_only: bool):
    from syncope.application.full_sync.models import PlaylistDeletion

    return FullSyncDeletionPlan(
        topology=plan.topology,
        scope_policy=plan.scope_policy,
        unlinks=(),
        playlist_purges=(),
        playlist_deletes=(
            PlaylistDeletion(
                pair_id="pair-1",
                manual=True,
                target=target,
                expected_pair_digest="a" * 64,
                cleanup_only=cleanup_only,
            ),
        ),
        catalog_delete_track_ids=(),
        preserved_tracks=(),
        warnings=(),
        config_fingerprint="9" * 64,
    )


async def test_full_sync_deletes_master_missing_playlist_file(tmp_path: Path) -> None:
    from syncope.application.deletion.models import DeletionTarget

    pc_root = tmp_path / "pc"
    phone_root = tmp_path / "phone"
    pc_root.mkdir()
    phone_root.mkdir()
    target_path = phone_root / "Mix.m3u8"
    target_path.write_bytes(b"#EXTM3U\n")
    pc_entry = _entry("pc", pc_root)
    phone_entry = _entry("phone", phone_root)
    target = DeviceLocation(phone_entry.device_id, str(target_path))
    phone_transport = WindowsDevice(phone_entry.device)
    from syncope.application.evidence import TransportEvidenceReader

    fact = (await TransportEvidenceReader().observe(phone_transport, phone_entry.device, (target,)))[0]
    assert fact is not None
    plan = _with_playlist_delete(
        FullSyncDeletionPlan(
            topology=SyncTopology.MASTER_PC,
            scope_policy=ScopePolicy.DEVICE,
            unlinks=(),
            playlist_purges=(),
            catalog_delete_track_ids=(),
            preserved_tracks=(),
            warnings=(),
            config_fingerprint="9" * 64,
        ),
        DeletionTarget(
            location=target,
            expected=FilePrecondition(size=fact.size, modified_at=fact.modified_at),
            sha256=hashlib.sha256(b"#EXTM3U\n").hexdigest(),
        ),
        cleanup_only=False,
    )
    actions: list[tuple[FullSyncActionKind, int, DeletionStepState]] = []

    async def on_action(kind, index, outcome):
        actions.append((kind, index, outcome.state))

    executor = FullSyncDeletionExecutor(
        {
            pc_entry.device_id: (pc_entry, WindowsDevice(pc_entry.device)),
            phone_entry.device_id: (phone_entry, WindowsDevice(phone_entry.device)),
        }
    )
    report = await executor.execute(plan, on_action=on_action)
    assert report.ok
    assert not target_path.exists()
    assert actions == [
        (FullSyncActionKind.PLAYLIST_DELETE, 0, DeletionStepState.RUNNING),
        (FullSyncActionKind.PLAYLIST_DELETE, 0, DeletionStepState.DONE),
    ]


async def test_cleanup_only_playlist_delete_requires_proven_absence(tmp_path: Path) -> None:
    from syncope.application.deletion.models import DeletionTarget

    pc_root = tmp_path / "pc"
    phone_root = tmp_path / "phone"
    pc_root.mkdir()
    phone_root.mkdir()
    target_path = phone_root / "Mix.m3u8"
    pc_entry = _entry("pc", pc_root)
    phone_entry = _entry("phone", phone_root)
    plan = _with_playlist_delete(
        FullSyncDeletionPlan(
            topology=SyncTopology.MASTER_PC,
            scope_policy=ScopePolicy.DEVICE,
            unlinks=(),
            playlist_purges=(),
            catalog_delete_track_ids=(),
            preserved_tracks=(),
            warnings=(),
            config_fingerprint="9" * 64,
        ),
        DeletionTarget(
            location=DeviceLocation(phone_entry.device_id, str(target_path)),
            expected=None,
            sha256=None,
        ),
        cleanup_only=True,
    )
    executor = FullSyncDeletionExecutor(
        {
            pc_entry.device_id: (pc_entry, WindowsDevice(pc_entry.device)),
            phone_entry.device_id: (phone_entry, WindowsDevice(phone_entry.device)),
        }
    )
    assert (await executor.execute(plan)).ok
    target_path.write_bytes(b"#EXTM3U\n")
    finalized = 0

    async def finalize() -> int:
        nonlocal finalized
        finalized += 1
        return 0

    report = await executor.execute(plan, finalize_database=finalize)
    assert not report.ok
    assert report.failed == 1
    assert finalized == 0
    assert target_path.exists()


async def test_stale_full_sync_unlink_leaves_the_file_alone(tmp_path: Path) -> None:
    pc_root = tmp_path / "pc"
    phone_root = tmp_path / "phone"
    pc_root.mkdir()
    phone_root.mkdir()
    target_path = phone_root / "A.flac"
    target_path.write_bytes(b"data")
    pc_entry = _entry("pc", pc_root)
    phone_entry = _entry("phone", phone_root)
    from syncope.application.deletion.models import DeletionTarget

    plan = FullSyncDeletionPlan(
        topology=SyncTopology.MASTER_PC,
        scope_policy=ScopePolicy.DEVICE,
        unlinks=(
            FullSyncUnlink(
                track_id=TrackId("track-1"),
                target=DeletionTarget(
                    location=DeviceLocation(phone_entry.device_id, str(target_path)),
                    expected=FilePrecondition(size=99, modified_at=datetime(2000, 1, 1, tzinfo=UTC)),
                    sha256=None,
                ),
            ),
        ),
        playlist_purges=(),
        catalog_delete_track_ids=(),
        preserved_tracks=(),
        warnings=(),
        config_fingerprint="9" * 64,
    )
    executor = FullSyncDeletionExecutor(
        {
            pc_entry.device_id: (pc_entry, WindowsDevice(pc_entry.device)),
            phone_entry.device_id: (phone_entry, WindowsDevice(phone_entry.device)),
        }
    )
    report = await executor.execute(plan)
    assert not report.ok
    assert target_path.read_bytes() == b"data"
