"""Android upload and download operations."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path, PurePosixPath

from syncope.domain.devices.models import Device
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.infra.adb._capabilities import CapabilityProbe, MutationCapabilities
from syncope.infra.adb._client import AdbGateway
from syncope.infra.adb._operations_local import (
    LocalFileBackend,
    _open_local_source,
    _prepare_local_destination,
    _translate_local,
)
from syncope.infra.adb._operations_support import (
    _check_remote_precondition,
    _cleanup_staging,
    _create_staging_directory,
    _regular_leaf,
    _resolve,
    _source_chunks,
)
from syncope.infra.adb._paths import (
    AndroidPathMap,
    ensure_parent_chain,
)
from syncope.infra.adb._shell import (
    exclusive_publish,
    hardlink,
    remove_file,
    touch_mtime,
)
from syncope.infra.adb._time import datetime_to_epoch_seconds, normalize_seconds
from syncope.infra.adb.errors import (
    AdbAlreadyExistsError,
    AdbDeviceError,
    AdbIOError,
    AdbNotFoundError,
    AdbPreconditionError,
    AdbTransportError,
    AdbUncertainMutationError,
    AdbUnsupportedCapabilityError,
)
from syncope.infra.fs.errors import (
    WindowsDeviceError,
)
from syncope.infra.fs.windows.local import LocalSource


async def push(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    local: Path,
    location: DeviceLocation,
    expected: FilePrecondition,
    probe: CapabilityProbe,
    local_backend: LocalFileBackend,
) -> None:
    """Upload a local source with an exact source guard and exclusive publication."""
    source: LocalSource | None = None
    staging: PurePosixPath | None = None
    payload: PurePosixPath | None = None
    published = False
    try:
        configured, physical_root, physical = await _resolve(gateway, device, path_map, location, probe)
        try:
            source = await _open_local_source(local_backend, local, expected)
        except asyncio.CancelledError:
            raise
        except BaseException as error:
            raise _translate_local(error) from error
        assert source is not None

        try:
            await ensure_parent_chain(gateway, physical_root, physical, create=False)
        except AdbNotFoundError:
            await ensure_parent_chain(gateway, physical_root, physical, create=True)
        existing = await gateway.stat(str(physical))
        if existing is not None:
            raise AdbAlreadyExistsError(f"target already exists: {configured}")
        capabilities = await probe.mutation(physical.parent)
        staging = await _create_staging_directory(gateway, physical.parent)
        payload = staging / "payload"
        normalized = normalize_seconds(source.modified_at)
        seconds = datetime_to_epoch_seconds(normalized)
        try:
            await gateway.send(str(payload), _source_chunks(source), mode=0o644, mtime=seconds)
        except asyncio.CancelledError:
            raise
        except WindowsDeviceError as error:
            raise _translate_local(error) from error
        try:
            await source.verify_unchanged(expected)
        except WindowsDeviceError as error:
            raise _translate_local(error) from error
        staged = await gateway.stat(str(payload))
        if staged is None or not staged.is_regular or staged.size != expected.size:
            raise AdbIOError(f"staged upload has unexpected size: {configured}")
        if not await touch_mtime(gateway, str(payload), seconds):
            raise AdbUnsupportedCapabilityError("device cannot set file mtimes")
        staged = await gateway.stat(str(payload))
        if staged is None or staged.mtime != seconds or staged.size != expected.size:
            raise AdbIOError(f"staged upload timestamp did not round-trip: {configured}")
        try:
            await _publish_push(gateway, capabilities, payload, physical, expected.size, seconds)
            published = True
        except asyncio.CancelledError:
            raise AdbUncertainMutationError(
                f"upload was cancelled during publication: {configured}",
                operation="push",
                path=str(physical),
                stage="publish",
            ) from None
        except AdbTransportError as error:
            raise AdbUncertainMutationError(
                f"upload transport failed during publication: {configured}",
                operation="push",
                path=str(physical),
                stage="publish",
            ) from error
        finally:
            if not published:
                with contextlib.suppress(AdbDeviceError):
                    await remove_file(gateway, str(payload))
    finally:
        if source is not None:
            with contextlib.suppress(BaseException):
                await source.close()
        if staging is not None and payload is not None:
            await _cleanup_staging(gateway, staging, payload)


async def _publish_push(
    gateway: AdbGateway,
    capabilities: MutationCapabilities,
    payload: PurePosixPath,
    target: PurePosixPath,
    size: int,
    mtime: int,
) -> None:
    """Publish a verified staging file using hard-link or exclusive copy."""
    if capabilities.hardlink_ok:
        linked = await hardlink(gateway, str(payload), str(target))
        if linked.status == 0:
            final = await gateway.stat(str(target))
            staged = await gateway.stat(str(payload))
            if (
                final is None
                or not final.is_regular
                or final.size != size
                or final.mtime != mtime
                or staged is None
                or (final.dev, final.ino) != (staged.dev, staged.ino)
            ):
                raise AdbUncertainMutationError(
                    f"hard-link publication could not be verified: {target}",
                    operation="push",
                    path=str(target),
                    stage="hardlink-verify",
                )
            return
        combined = linked.output.decode("utf-8", "replace").casefold()
        if "file exists" in combined or "already exists" in combined:
            raise AdbAlreadyExistsError(f"target already exists: {target}")
        unsupported = any(
            marker in combined
            for marker in (
                "cross-device link",
                "not supported",
                "operation not permitted",
                "invalid cross-device",
            )
        )
        if not unsupported:
            raise AdbUncertainMutationError(
                f"hard-link publication failed ambiguously: {target}",
                operation="push",
                path=str(target),
                stage="hardlink-publish",
            )
        if not capabilities.exclusive_ok:
            raise AdbIOError(f"hard-link publication failed: {combined.strip() or 'unknown error'}")
    if not capabilities.exclusive_ok:
        raise AdbUnsupportedCapabilityError("target filesystem has no verified exclusive publication")
    code = await exclusive_publish(gateway, str(payload), str(target), size=size, mtime=mtime)
    if code == 1:
        raise AdbAlreadyExistsError(f"target already exists: {target}")
    if code == 6:
        try:
            existing = await gateway.stat(str(target))
        except AdbTransportError as error:
            raise AdbUncertainMutationError(
                f"exclusive publication result could not be verified: {target}",
                operation="push",
                path=str(target),
                stage="exclusive-create-verify",
            ) from error
        if existing is not None:
            raise AdbAlreadyExistsError(f"target already exists: {target}")
        raise AdbIOError(f"exclusive publication could not create the target: {target}")
    if code != 0:
        raise AdbUncertainMutationError(
            f"exclusive publication failed after possible side effect: {target}",
            operation="push",
            path=str(target),
            stage="exclusive-publish",
        )
    final = await gateway.stat(str(target))
    if final is None or not final.is_regular or final.size != size or final.mtime != mtime:
        raise AdbUncertainMutationError(
            f"published file could not be verified: {target}",
            operation="push",
            path=str(target),
            stage="exclusive-verify",
        )


async def pull(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    location: DeviceLocation,
    local: Path,
    expected: FilePrecondition,
    probe: CapabilityProbe,
    local_backend: LocalFileBackend,
) -> None:
    """Download a remote file into an owned local temporary and publish it."""
    configured, physical_root, physical = await _resolve(gateway, device, path_map, location, probe)
    observed = await _regular_leaf(gateway, physical_root, physical)
    _check_remote_precondition(observed, expected, str(configured))
    try:
        destination = await _prepare_local_destination(local_backend, local)
    except asyncio.CancelledError:
        raise
    except BaseException as error:
        raise _translate_local(error) from error
    try:
        total = 0
        try:
            try:
                async for chunk in gateway.recv(str(physical)):
                    total += len(chunk)
                    if total > observed.size:
                        raise AdbPreconditionError(f"remote file grew during transfer: {configured}")
                    await destination.write(chunk)
            except asyncio.CancelledError:
                raise
            if total != observed.size:
                raise AdbPreconditionError(f"remote file changed size during transfer: {configured}")
            await destination.verify_size(observed.size)
            final = await gateway.stat(str(physical))
            _check_remote_precondition(final, expected, str(configured))
            if final is not None and (final.dev, final.ino) != (observed.dev, observed.ino):
                raise AdbPreconditionError(f"remote file was replaced during transfer: {configured}")
            await destination.set_modified_at(observed.modified_at)
            if await destination.modified_at() != observed.modified_at:
                raise AdbIOError(f"local timestamp did not round-trip: {local}")
            await destination.flush()
            try:
                await destination.publish()
            except asyncio.CancelledError:
                if destination.published:
                    raise AdbUncertainMutationError(
                        f"download was cancelled during local publication: {local}",
                        operation="pull",
                        path=str(local),
                        stage="publish",
                    ) from None
                raise
            except BaseException as error:
                raise _translate_local(error) from error
        except WindowsDeviceError as error:
            raise _translate_local(error) from error
    finally:
        with contextlib.suppress(BaseException):
            await destination.close()
