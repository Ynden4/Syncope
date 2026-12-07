"""Android playlist capability probes."""

from __future__ import annotations

from pathlib import PurePosixPath
from uuid import uuid4

from syncope.domain.devices.models import Device
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.errors import PlaylistPublishRejected
from syncope.domain.playlists.paths import validate_playlist_location
from syncope.domain.playlists.publish import claim_bytes
from syncope.exceptions import DomainError
from syncope.infra.adb._capabilities import CapabilityProbe
from syncope.infra.adb._client import AdbGateway
from syncope.infra.adb._paths import (
    AndroidPathMap,
    verify_root,
)
from syncope.infra.adb._playlist_io import (
    _CLAIM_MTIME,
    _chunks,
    _read_remote,
    _regular_target,
    _resolve,
)
from syncope.infra.adb._playlist_rename import _rename
from syncope.infra.adb._shell import (
    directory_mode,
    exclusive_publish,
    hardlink,
    make_directory,
    remove_directory,
    remove_file,
    stat_path,
    symlink_mode,
)
from syncope.infra.adb.errors import AdbDeviceError, AdbTransportError


async def _probe_rename_mode(gateway: AdbGateway, directory: PurePosixPath, mode: str) -> bool:
    probe_dir = directory / f".syncope-playlist-probe-{uuid4().hex}"
    if not await make_directory(gateway, str(probe_dir)):
        return False
    source = probe_dir / "source"
    target = probe_dir / "target"
    try:
        await gateway.send(str(source), _chunks(b"renamed-playlist"), mode=0o600, mtime=1_700_000_000)
        await gateway.send(str(target), _chunks(b"old-playlist"), mode=0o600, mtime=1_700_000_001)
        source_before = await stat_path(gateway, str(source))
        if source_before is None or source_before.ino is None or source_before.dev is None:
            return False
        try:
            result = await _rename(gateway, source, target, mode)
        except AdbTransportError:
            return False
        if result.status != 0:
            return False
        source_after = await stat_path(gateway, str(source))
        target_after = await stat_path(gateway, str(target))
        if source_after is not None or target_after is None or not target_after.is_regular:
            return False
        if target_after.size != len(b"renamed-playlist") or target_after.mtime != 1_700_000_000:
            return False
        # A copy fallback would allocate a new inode. Same-device inode
        # preservation proves that the destination was replaced by rename.
        if target_after.ino != source_before.ino or target_after.dev != source_before.dev:
            return False
        return await _read_remote(gateway, target, target_after.size) == b"renamed-playlist"
    except AdbDeviceError:
        return False
    finally:
        await remove_file(gateway, str(source))
        await remove_file(gateway, str(target))
        await remove_directory(gateway, str(probe_dir))


async def _probe_rename(gateway: AdbGateway, directory: PurePosixPath) -> str | None:
    """Prove a no-copy exact rename, preferring GNU and falling back to Toybox."""
    for mode in ("gnu-no-copy", "toybox"):
        if await _probe_rename_mode(gateway, directory, mode):
            return mode
    return None


async def _probe_directory(
    gateway: AdbGateway,
    physical_root: PurePosixPath,
    physical_target: PurePosixPath,
) -> PurePosixPath:
    """Deepest existing non-symlink directory on the target chain."""
    if not physical_target.is_relative_to(physical_root):
        raise PlaylistPublishRejected("playlist target is outside its mapped root")
    relative = physical_target.parent.relative_to(physical_root)
    current = physical_root
    deepest = physical_root
    for part in (None, *relative.parts):
        if part is not None:
            current = current / part
        observed = await stat_path(gateway, str(current))
        if observed is None:
            break
        if symlink_mode(observed.mode) or not directory_mode(observed.mode):
            raise PlaylistPublishRejected(f"playlist parent is not a safe directory: {current}")
        deepest = current
    return deepest


async def _probe_create(gateway: AdbGateway, directory: PurePosixPath) -> bool:
    """Prove an absent-path hard-link publication that never replaces a target."""
    probe_dir = directory / f".syncope-playlist-probe-create-{uuid4().hex}"
    if not await make_directory(gateway, str(probe_dir)):
        return False
    source = probe_dir / "source"
    target = probe_dir / "target"
    occupied = probe_dir / "occupied"
    try:
        await gateway.send(str(source), _chunks(b"created-playlist"), mode=0o600, mtime=1_700_000_000)
        source_stat = await stat_path(gateway, str(source))
        if source_stat is None or not source_stat.is_regular or source_stat.ino is None or source_stat.dev is None:
            return False
        absent = await hardlink(gateway, str(source), str(target))
        if absent.status != 0:
            return False
        target_stat = await stat_path(gateway, str(target))
        if (
            target_stat is None
            or not target_stat.is_regular
            or target_stat.ino != source_stat.ino
            or target_stat.dev != source_stat.dev
            or target_stat.size != len(b"created-playlist")
        ):
            return False
        if await _read_remote(gateway, target, target_stat.size) != b"created-playlist":
            return False
        await gateway.send(str(occupied), _chunks(b"foreign-playlist"), mode=0o600, mtime=1_700_000_001)
        occupied_before = await stat_path(gateway, str(occupied))
        second = await hardlink(gateway, str(source), str(occupied))
        occupied_after = await stat_path(gateway, str(occupied))
        if second.status == 0 or occupied_after is None or occupied_before != occupied_after:
            return False
        return await _read_remote(gateway, occupied, occupied_after.size) == b"foreign-playlist"
    except AdbDeviceError:
        return False
    finally:
        await remove_file(gateway, str(source))
        await remove_file(gateway, str(target))
        await remove_file(gateway, str(occupied))
        await remove_directory(gateway, str(probe_dir))


async def _probe_claim_create(gateway: AdbGateway, directory: PurePosixPath) -> str | None:
    """Prove exclusive claim creation plus a no-copy rename over that claim."""
    probe_dir = directory / f".syncope-probe-claim-{uuid4().hex}"
    if not await make_directory(gateway, str(probe_dir)):
        return None
    source = probe_dir / "source"
    target = probe_dir / "target"
    payload = probe_dir / "payload"
    marker = claim_bytes(uuid4().hex)
    try:
        await gateway.send(str(source), _chunks(marker), mode=0o600, mtime=_CLAIM_MTIME)
        code = await exclusive_publish(
            gateway,
            str(source),
            str(target),
            size=len(marker),
            mtime=_CLAIM_MTIME,
        )
        if code != 0:
            return None
        observed = await stat_path(gateway, str(target))
        if (
            observed is None
            or not observed.is_regular
            or observed.size != len(marker)
            or observed.mtime != _CLAIM_MTIME
        ):
            return None
        if await _read_remote(gateway, target, observed.size) != marker:
            return None
        second = await exclusive_publish(
            gateway,
            str(source),
            str(target),
            size=len(marker),
            mtime=_CLAIM_MTIME,
        )
        if second != 1:
            return None
        if await _read_remote(gateway, target, observed.size) != marker:
            return None
        rename_mode = await _probe_rename(gateway, probe_dir)
        if rename_mode is None:
            return None
        await gateway.send(str(payload), _chunks(b"created-playlist"), mode=0o600, mtime=_CLAIM_MTIME)
        payload_stat = await stat_path(gateway, str(payload))
        if payload_stat is None or not payload_stat.is_regular or payload_stat.ino is None or payload_stat.dev is None:
            return None
        result = await _rename(gateway, payload, target, rename_mode)
        if result.status != 0:
            return None
        final = await stat_path(gateway, str(target))
        if (
            final is None
            or not final.is_regular
            or final.size != len(b"created-playlist")
            or final.mtime != _CLAIM_MTIME
            or final.ino != payload_stat.ino
            or final.dev != payload_stat.dev
        ):
            return None
        if await _read_remote(gateway, target, final.size) != b"created-playlist":
            return None
        return rename_mode
    except AdbDeviceError:
        return None
    finally:
        await remove_file(gateway, str(source))
        await remove_file(gateway, str(target))
        await remove_file(gateway, str(payload))
        await remove_directory(gateway, str(probe_dir))


async def _remove_claim_prefix(
    gateway: AdbGateway,
    physical: PurePosixPath,
    claim: bytes,
) -> bool:
    """Remove a claim only while its bytes are a prefix of the sealed marker."""
    observed = await stat_path(gateway, str(physical))
    if observed is None:
        return True
    if not observed.is_regular or observed.size > len(claim):
        return False
    data = await _read_remote(gateway, physical, observed.size)
    if not claim.startswith(data):
        return False
    return await remove_file(gateway, str(physical))


async def _remove_claim_exact(
    gateway: AdbGateway,
    physical: PurePosixPath,
    claim: bytes,
) -> bool:
    """Remove a claim only when it still matches the exact marker."""
    observed = await stat_path(gateway, str(physical))
    if observed is None:
        return True
    if not observed.is_regular or observed.size != len(claim):
        return False
    if await _read_remote(gateway, physical, observed.size) != claim:
        return False
    return await remove_file(gateway, str(physical))


async def create_supported(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    probe: CapabilityProbe,
    location: DeviceLocation,
) -> bool:
    """Report whether this root has a hardlink or exclusive-claim create primitive."""
    try:
        validate_playlist_location(device, location)
        _configured, physical_root, physical = await _resolve(gateway, device, path_map, probe, location)
        directory = await _probe_directory(gateway, physical_root, physical)
        if await _probe_create(gateway, directory):
            return True
        return await _probe_claim_create(gateway, directory) is not None
    except (AdbDeviceError, PlaylistPublishRejected, DomainError):
        return False


async def replace_supported(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    probe: CapabilityProbe,
    location: DeviceLocation,
) -> bool:
    """Report whether this exact target root has a verified no-copy rename."""
    try:
        await probe.require_tool("mv")
        configured, physical_root, physical = await _resolve(gateway, device, path_map, probe, location)
        await _regular_target(gateway, physical_root, physical)
        await verify_root(gateway, device, path_map, configured, physical_root)
        return (await _probe_rename(gateway, physical.parent)) is not None
    except (AdbDeviceError, PlaylistPublishRejected):
        return False
