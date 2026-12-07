"""Android playlist read and replacement operations."""

from __future__ import annotations

import asyncio
from uuid import uuid4

from syncope.domain.devices.models import Device
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.errors import PlaylistPublishRejected, PlaylistPublishUncertain
from syncope.domain.playlists.publish import PlaylistReplaceRequest
from syncope.infra.adb._capabilities import CapabilityProbe
from syncope.infra.adb._client import AdbGateway
from syncope.infra.adb._paths import (
    AndroidPathMap,
    verify_root,
)
from syncope.infra.adb._playlist_io import (
    MAX_PLAYLIST_BYTES,
    _chunks,
    _digest,
    _read_remote,
    _regular_target,
    _resolve,
)
from syncope.infra.adb._playlist_probes import _probe_rename
from syncope.infra.adb._playlist_rename import _rename
from syncope.infra.adb._shell import (
    make_directory,
    remove_directory,
    remove_file,
    stat_path,
)
from syncope.infra.adb._time import datetime_to_epoch_seconds
from syncope.infra.adb.errors import AdbTransportError


async def read_playlist(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    probe: CapabilityProbe,
    location: DeviceLocation,
    expected: FilePrecondition,
    max_bytes: int,
) -> bytes:
    _configured, physical_root, physical = await _resolve(gateway, device, path_map, probe, location)
    observed = await _regular_target(gateway, physical_root, physical)
    if observed.size != expected.size or observed.mtime != datetime_to_epoch_seconds(expected.modified_at):
        raise PlaylistPublishRejected("playlist no longer matches its precondition")
    if observed.size > max_bytes:
        raise PlaylistPublishRejected("playlist exceeds the read limit")
    return await _read_remote(gateway, physical, observed.size)


async def replace_playlist(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    probe: CapabilityProbe,
    request: PlaylistReplaceRequest,
) -> None:
    configured, physical_root, physical = await _resolve(gateway, device, path_map, probe, request.location)
    await probe.require_tool("mv")
    observed = await _regular_target(gateway, physical_root, physical)
    if observed.size != request.expected.size or observed.mtime != datetime_to_epoch_seconds(
        request.expected.modified_at
    ):
        raise PlaylistPublishRejected("playlist no longer matches its precondition")
    if observed.size > MAX_PLAYLIST_BYTES:
        raise PlaylistPublishRejected("playlist exceeds the bounded read limit")
    original = await _read_remote(gateway, physical, observed.size)
    if _digest(original) != request.original_sha256:
        raise PlaylistPublishRejected("playlist bytes do not match the sealed original digest")
    rename_mode = await _probe_rename(gateway, physical.parent)
    if rename_mode is None:
        raise PlaylistPublishRejected("Android target root has no verified no-copy rename primitive")

    staging_dir = physical.parent / f".syncope-playlist-stage-{uuid4().hex}"
    if not await make_directory(gateway, str(staging_dir)):
        raise PlaylistPublishRejected("cannot create an owned Android playlist staging directory")
    stage = staging_dir / "payload"
    dispatched = False
    try:
        await probe.require_tool("stat")
        await gateway.send(
            str(stage),
            _chunks(request.output),
            mode=0o600,
            mtime=datetime_to_epoch_seconds(request.expected.modified_at),
        )
        staged = await stat_path(gateway, str(stage))
        if staged is None or not staged.is_regular or staged.size != len(request.output):
            raise PlaylistPublishRejected("staged playlist has an unexpected size")
        if await _read_remote(gateway, stage, staged.size) != request.output:
            raise PlaylistPublishRejected("staged playlist readback differs from the intended output")
        current = await stat_path(gateway, str(physical))
        if (
            current is None
            or not current.is_regular
            or current.size != observed.size
            or current.mtime != observed.mtime
        ):
            raise PlaylistPublishRejected("playlist changed before replacement")
        original_again = await _read_remote(gateway, physical, observed.size)
        if _digest(original_again) != request.original_sha256:
            raise PlaylistPublishRejected("playlist changed before replacement")
        await verify_root(gateway, device, path_map, configured, physical_root)
        try:
            dispatched = True
            result = await _rename(gateway, stage, physical, rename_mode)
        except asyncio.CancelledError:
            raise PlaylistPublishUncertain("playlist rename was cancelled after dispatch") from None
        except AdbTransportError as exc:
            raise PlaylistPublishUncertain("playlist rename transport failed after dispatch") from exc
        final = await stat_path(gateway, str(physical))
        if result.status != 0:
            if (
                final is not None
                and final.is_regular
                and final.size == request.expected.size
                and final.mtime == datetime_to_epoch_seconds(request.expected.modified_at)
            ):
                final_data = await _read_remote(gateway, physical, final.size)
                if _digest(final_data) == request.original_sha256:
                    raise PlaylistPublishRejected("Android playlist rename was refused")
            raise PlaylistPublishUncertain("Android playlist rename returned an unproven status")
        if final is None or not final.is_regular or final.size != len(request.output):
            raise PlaylistPublishUncertain("Android playlist rename did not produce the intended target")
        published = await _read_remote(gateway, physical, final.size)
        if _digest(published) != request.output_sha256:
            raise PlaylistPublishUncertain("Android published playlist digest differs from the intended output")
        await verify_root(gateway, device, path_map, configured, physical_root)
    except (PlaylistPublishRejected, PlaylistPublishUncertain):
        raise
    except Exception as exc:
        if dispatched:
            raise PlaylistPublishUncertain(f"Android playlist replacement could not be verified: {exc}") from exc
        raise PlaylistPublishRejected(f"Android playlist replacement failed before dispatch: {exc}") from exc
    finally:
        await remove_file(gateway, str(stage))
        await remove_directory(gateway, str(staging_dir))
