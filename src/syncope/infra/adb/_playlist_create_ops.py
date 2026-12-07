"""Android playlist creation operations."""

from __future__ import annotations

import asyncio
from pathlib import PurePosixPath
from uuid import uuid4

from syncope.domain.devices.models import Device
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.errors import PlaylistPublishRejected, PlaylistPublishUncertain
from syncope.domain.playlists.paths import validate_playlist_location
from syncope.domain.playlists.publish import claim_bytes
from syncope.infra.adb._capabilities import CapabilityProbe
from syncope.infra.adb._client import AdbGateway
from syncope.infra.adb._paths import (
    AndroidPathMap,
    ensure_parent_chain,
    verify_root,
)
from syncope.infra.adb._playlist_io import (
    _CLAIM_MTIME,
    _chunks,
    _digest,
    _read_remote,
    _resolve,
)
from syncope.infra.adb._playlist_probes import (
    _probe_claim_create,
    _probe_create,
    _probe_directory,
    _remove_claim_exact,
    _remove_claim_prefix,
)
from syncope.infra.adb._playlist_rename import _rename
from syncope.infra.adb._shell import (
    exclusive_publish,
    hardlink,
    make_directory,
    remove_directory,
    remove_file,
    stat_path,
)
from syncope.infra.adb.errors import AdbDeviceError, AdbTransportError


async def _create_hardlink(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    configured: PurePosixPath,
    physical_root: PurePosixPath,
    physical: PurePosixPath,
    content: bytes,
) -> None:
    """Create one absent playlist with a proven no-copy, no-replace hard link."""
    try:
        await ensure_parent_chain(gateway, physical_root, physical, create=True)
    except AdbDeviceError as exc:
        raise PlaylistPublishRejected(f"Android playlist destination cannot be prepared: {exc}") from exc
    existing = await stat_path(gateway, str(physical))
    if existing is not None:
        raise PlaylistPublishRejected("Android playlist target is already occupied")
    await verify_root(gateway, device, path_map, configured, physical_root)

    staging_dir = physical.parent / f".syncope-playlist-stage-{uuid4().hex}"
    if not await make_directory(gateway, str(staging_dir)):
        raise PlaylistPublishRejected("cannot create an owned Android playlist staging directory")
    stage = staging_dir / "payload"
    dispatched = False
    try:
        await gateway.send(str(stage), _chunks(content), mode=0o600, mtime=_CLAIM_MTIME)
        staged = await stat_path(gateway, str(stage))
        if staged is None or not staged.is_regular or staged.size != len(content):
            raise PlaylistPublishRejected("staged playlist has an unexpected size")
        if await _read_remote(gateway, stage, staged.size) != content:
            raise PlaylistPublishRejected("staged playlist readback differs from the intended output")
        if await stat_path(gateway, str(physical)) is not None:
            raise PlaylistPublishRejected("Android playlist target appeared before publication")
        await verify_root(gateway, device, path_map, configured, physical_root)
        try:
            dispatched = True
            result = await hardlink(gateway, str(stage), str(physical))
        except asyncio.CancelledError:
            raise PlaylistPublishUncertain("Android playlist create was cancelled after dispatch") from None
        except AdbTransportError as exc:
            raise PlaylistPublishUncertain("Android playlist create transport failed after dispatch") from exc
        final = await stat_path(gateway, str(physical))
        if result.status != 0:
            if final is None:
                raise PlaylistPublishRejected("Android playlist create was refused")
            raise PlaylistPublishUncertain("Android playlist create returned an unproven status")
        if (
            final is None
            or not final.is_regular
            or staged.ino is None
            or final.ino != staged.ino
            or final.dev != staged.dev
            or final.size != len(content)
        ):
            raise PlaylistPublishUncertain("Android playlist create did not produce the intended target")
        published_bytes = await _read_remote(gateway, physical, final.size)
        if _digest(published_bytes) != _digest(content):
            raise PlaylistPublishUncertain("Android created playlist digest differs from the intended output")
        await verify_root(gateway, device, path_map, configured, physical_root)
    except (PlaylistPublishRejected, PlaylistPublishUncertain):
        raise
    except Exception as exc:
        if dispatched:
            raise PlaylistPublishUncertain(f"Android playlist create could not be verified: {exc}") from exc
        raise PlaylistPublishRejected(f"Android playlist create failed before dispatch: {exc}") from exc
    finally:
        await remove_file(gateway, str(stage))
        await remove_directory(gateway, str(staging_dir))


async def _create_claim(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    configured: PurePosixPath,
    physical_root: PurePosixPath,
    physical: PurePosixPath,
    content: bytes,
    rename_mode: str,
) -> None:
    """Reserve the target with O_EXCL and publish content by no-copy rename."""
    try:
        await ensure_parent_chain(gateway, physical_root, physical, create=True)
    except AdbDeviceError as exc:
        raise PlaylistPublishRejected(f"Android playlist destination cannot be prepared: {exc}") from exc
    existing = await stat_path(gateway, str(physical))
    if existing is not None:
        raise PlaylistPublishRejected("Android playlist target is already occupied")
    await verify_root(gateway, device, path_map, configured, physical_root)

    staging_dir = physical.parent / f".syncope-playlist-stage-{uuid4().hex}"
    if not await make_directory(gateway, str(staging_dir)):
        raise PlaylistPublishRejected("cannot create an owned Android playlist staging directory")
    claim = claim_bytes(uuid4().hex)
    claim_source = staging_dir / "claim"
    payload = staging_dir / "payload"
    claim_created = False
    dispatched = False
    try:
        await gateway.send(str(claim_source), _chunks(claim), mode=0o600, mtime=_CLAIM_MTIME)
        code = await exclusive_publish(
            gateway,
            str(claim_source),
            str(physical),
            size=len(claim),
            mtime=_CLAIM_MTIME,
        )
        if code == 1:
            raise PlaylistPublishRejected("Android playlist target is already occupied")
        if code == 6:
            raise PlaylistPublishRejected("Android playlist claim could not be created")
        if code in (2, 3, 4):
            if not await _remove_claim_prefix(gateway, physical, claim):
                raise PlaylistPublishUncertain("Android playlist claim could not be cleaned")
            raise PlaylistPublishRejected("Android playlist claim was not verified")
        claim_created = True
        claimed = await stat_path(gateway, str(physical))
        if (
            claimed is None
            or not claimed.is_regular
            or claimed.size != len(claim)
            or claimed.mtime != _CLAIM_MTIME
            or await _read_remote(gateway, physical, claimed.size) != claim
        ):
            raise PlaylistPublishRejected("Android playlist claim has unexpected facts")
        await gateway.send(str(payload), _chunks(content), mode=0o600, mtime=_CLAIM_MTIME)
        staged = await stat_path(gateway, str(payload))
        if staged is None or not staged.is_regular or staged.size != len(content):
            raise PlaylistPublishRejected("staged playlist has an unexpected size")
        if await _read_remote(gateway, payload, staged.size) != content:
            raise PlaylistPublishRejected("staged playlist readback differs from the intended output")
        current = await stat_path(gateway, str(physical))
        if (
            current is None
            or not current.is_regular
            or current.size != len(claim)
            or current.mtime != _CLAIM_MTIME
            or await _read_remote(gateway, physical, current.size) != claim
        ):
            raise PlaylistPublishRejected("Android playlist claim changed before publication")
        await verify_root(gateway, device, path_map, configured, physical_root)
        try:
            dispatched = True
            result = await _rename(gateway, payload, physical, rename_mode)
        except asyncio.CancelledError:
            raise PlaylistPublishUncertain("Android playlist create was cancelled after dispatch") from None
        except AdbTransportError as exc:
            raise PlaylistPublishUncertain("Android playlist create transport failed after dispatch") from exc
        final = await stat_path(gateway, str(physical))
        if result.status != 0:
            if final is not None and final.is_regular and final.size == len(content):
                final_bytes = await _read_remote(gateway, physical, final.size)
                if _digest(final_bytes) == _digest(content):
                    await verify_root(gateway, device, path_map, configured, physical_root)
                    return
            raise PlaylistPublishUncertain("Android playlist create rename returned an unproven status")
        if final is None or not final.is_regular or final.size != len(content):
            raise PlaylistPublishUncertain("Android playlist create did not produce the intended target")
        published_bytes = await _read_remote(gateway, physical, final.size)
        if _digest(published_bytes) != _digest(content):
            raise PlaylistPublishUncertain("Android created playlist digest differs from the intended output")
        await verify_root(gateway, device, path_map, configured, physical_root)
    except (PlaylistPublishRejected, PlaylistPublishUncertain):
        if claim_created and not dispatched and not await _remove_claim_exact(gateway, physical, claim):
            raise PlaylistPublishUncertain("Android playlist claim could not be cleaned") from None
        raise
    except Exception as exc:
        if claim_created and not dispatched and not await _remove_claim_exact(gateway, physical, claim):
            raise PlaylistPublishUncertain("Android playlist claim could not be cleaned") from exc
        if dispatched:
            raise PlaylistPublishUncertain(f"Android playlist create could not be verified: {exc}") from exc
        raise PlaylistPublishRejected(f"Android playlist create failed before dispatch: {exc}") from exc
    finally:
        await remove_file(gateway, str(claim_source))
        await remove_file(gateway, str(payload))
        await remove_directory(gateway, str(staging_dir))


async def create_playlist(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    probe: CapabilityProbe,
    location: DeviceLocation,
    content: bytes,
) -> None:
    """Create one absent playlist with a proven no-overwrite publication primitive."""
    validate_playlist_location(device, location)
    configured, physical_root, physical = await _resolve(gateway, device, path_map, probe, location)
    directory = await _probe_directory(gateway, physical_root, physical)
    if await _probe_create(gateway, directory):
        await _create_hardlink(
            gateway,
            device,
            path_map,
            configured,
            physical_root,
            physical,
            content,
        )
        return
    rename_mode = await _probe_claim_create(gateway, directory)
    if rename_mode is None:
        raise PlaylistPublishRejected("Android target root has no verified no-copy create primitive")
    await _create_claim(
        gateway,
        device,
        path_map,
        configured,
        physical_root,
        physical,
        content,
        rename_mode,
    )
