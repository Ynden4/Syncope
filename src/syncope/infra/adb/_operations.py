"""File operations for the Android transport."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path, PurePosixPath
from typing import Protocol
from uuid import uuid4

from syncope.domain.devices.models import Device
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.infra.adb._capabilities import CapabilityProbe, MutationCapabilities
from syncope.infra.adb._client import MAX_SYNC_PATH, AdbGateway, RemoteStat
from syncope.infra.adb._paths import (
    AndroidPathMap,
    ensure_parent_chain,
    validate_device_location,
    verify_root,
)
from syncope.infra.adb._shell import (
    dd_slice,
    exclusive_publish,
    hardlink,
    make_directory,
    remove_checked,
    remove_directory,
    remove_file,
    touch_mtime,
)
from syncope.infra.adb._time import datetime_to_epoch_seconds, normalize_seconds
from syncope.infra.adb.errors import (
    AdbAccessError,
    AdbAlreadyExistsError,
    AdbConfigurationError,
    AdbDeviceError,
    AdbIOError,
    AdbNotAFileError,
    AdbNotFoundError,
    AdbOperationCancelledError,
    AdbPreconditionError,
    AdbTransportError,
    AdbUncertainMutationError,
    AdbUnsafePathError,
    AdbUnsupportedCapabilityError,
)
from syncope.infra.fs.errors import (
    DeviceAccessError,
    DeviceAlreadyExistsError,
    DeviceConfigurationError,
    DeviceNotFoundError,
    DeviceOperationCancelledError,
    DevicePreconditionError,
    DeviceUnsafePathError,
    UnsupportedPlatformError,
    WindowsDeviceError,
)
from syncope.infra.fs.windows.local import LocalSource, LocalTemp

_CHUNK = 64 * 1024


class LocalFileBackend(Protocol):
    """Local side of a transfer; the default implementation is Windows-only."""

    def open_source(self, path: Path, expected: FilePrecondition) -> LocalSource:
        """Open a local regular source and verify its observed state."""

    def prepare_destination(self, path: Path) -> LocalTemp:
        """Create an owned temporary local destination."""


def _translate_local(error: BaseException) -> AdbDeviceError:
    """Translate a Windows-local failure into the Android error hierarchy."""
    if isinstance(error, DeviceAlreadyExistsError):
        return AdbAlreadyExistsError(str(error))
    if isinstance(error, DevicePreconditionError):
        return AdbPreconditionError(str(error))
    if isinstance(error, DeviceNotFoundError):
        return AdbNotFoundError(str(error))
    if isinstance(error, DeviceAccessError):
        return AdbAccessError(str(error))
    if isinstance(error, DeviceUnsafePathError):
        return AdbUnsafePathError(str(error))
    if isinstance(error, DeviceConfigurationError):
        return AdbConfigurationError(str(error))
    if isinstance(error, DeviceOperationCancelledError):
        return AdbOperationCancelledError(str(error))
    if isinstance(error, UnsupportedPlatformError):
        return AdbUnsupportedCapabilityError(str(error))
    if isinstance(error, WindowsDeviceError):
        return AdbIOError(str(error))
    return AdbIOError(str(error))


async def _open_local_source(
    backend: LocalFileBackend,
    local: Path,
    expected: FilePrecondition,
) -> LocalSource:
    """Open a local source off the event loop and clean it up on cancellation."""
    future = asyncio.get_running_loop().run_in_executor(None, backend.open_source, local, expected)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        source = await future
        with contextlib.suppress(BaseException):
            await source.close()
        raise


async def _prepare_local_destination(backend: LocalFileBackend, local: Path) -> LocalTemp:
    """Create a local temporary destination off the event loop."""
    future = asyncio.get_running_loop().run_in_executor(None, backend.prepare_destination, local)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        destination = await future
        with contextlib.suppress(BaseException):
            await destination.close()
        raise


async def _resolve(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    location: DeviceLocation,
    probe: CapabilityProbe,
) -> tuple[PurePosixPath, PurePosixPath, PurePosixPath]:
    """Validate a location and resolve its configured and physical paths."""
    configured = validate_device_location(device, location)
    await probe.base()
    mapping = await path_map.ensure(gateway, require_all=False)
    physical_root = path_map.physical_root(configured, mapping)
    physical = path_map.physical(configured, mapping)
    if len(str(physical).encode("utf-8", "surrogateescape")) > MAX_SYNC_PATH:
        raise AdbConfigurationError(f"ADB sync path is limited to {MAX_SYNC_PATH} bytes: {configured}")
    return configured, physical_root, physical


def _check_remote_precondition(observed: RemoteStat | None, expected: FilePrecondition, path: str) -> None:
    """Require the remote file to still match the caller's observation."""
    if observed is None:
        raise AdbNotFoundError(f"path does not exist: {path}")
    expected_seconds = datetime_to_epoch_seconds(expected.modified_at)
    if observed.size != expected.size or observed.mtime != expected_seconds:
        raise AdbPreconditionError(f"remote file does not match its observed state: {path}")


async def _regular_leaf(
    gateway: AdbGateway,
    physical_root: PurePosixPath,
    physical: PurePosixPath,
    *,
    create_parent: bool = False,
) -> RemoteStat:
    """Check the parent chain and require a regular, non-link leaf."""
    await ensure_parent_chain(gateway, physical_root, physical, create=create_parent)
    observed = await gateway.stat(str(physical))
    if observed is None:
        raise AdbNotFoundError(f"path does not exist: {physical}")
    if observed.is_symlink:
        raise AdbUnsafePathError(f"symlink is not allowed: {physical}")
    if not observed.is_regular:
        raise AdbNotAFileError(f"not a regular file: {physical}")
    return observed


async def exists(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    location: DeviceLocation,
    probe: CapabilityProbe,
) -> bool:
    """Report a confirmed regular-file presence; errors never become absence."""
    configured, physical_root, physical = await _resolve(gateway, device, path_map, location, probe)
    try:
        await ensure_parent_chain(gateway, physical_root, physical, create=False)
        observed = await gateway.stat(str(physical))
    except AdbNotFoundError:
        await verify_root(gateway, device, path_map, configured, physical_root)
        return False
    if observed is None:
        await verify_root(gateway, device, path_map, configured, physical_root)
        return False
    if observed.is_symlink:
        raise AdbUnsafePathError(f"symlink is not allowed: {configured}")
    if not observed.is_regular:
        raise AdbNotAFileError(f"not a regular file: {configured}")
    return True


async def read_slice(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    location: DeviceLocation,
    offset: int,
    size: int,
    probe: CapabilityProbe,
) -> bytes:
    """Read only the requested byte range with dd."""
    if type(offset) is not int or offset < 0:
        raise AdbConfigurationError("slice offset must be a non-negative integer")
    if type(size) is not int or size < 0:
        raise AdbConfigurationError("slice size must be a non-negative integer")
    configured, physical_root, physical = await _resolve(gateway, device, path_map, location, probe)
    await probe.require_tool("dd")
    observed = await _regular_leaf(gateway, physical_root, physical)
    if size == 0 or offset >= observed.size:
        return b""
    wanted = min(size, observed.size - offset)
    mode = probe.slice_mode(physical_root)
    if mode == "unknown":
        sample = min(wanted, 16)
        fast_sample = await dd_slice(gateway, str(physical), offset, sample, bytewise=False)
        byte_sample = await dd_slice(gateway, str(physical), offset, sample, bytewise=True)
        mode = "fast" if fast_sample == byte_sample and len(fast_sample) == sample else "bytewise"
        probe.record_slice_mode(physical_root, mode)
        if len(byte_sample) != sample:
            raise AdbIOError(f"short remote slice for {configured}: {len(byte_sample)} != {sample}")
    data = await dd_slice(gateway, str(physical), offset, wanted, bytewise=mode == "bytewise")
    if len(data) != wanted and mode == "fast":
        data = await dd_slice(gateway, str(physical), offset, wanted, bytewise=True)
        if len(data) == wanted:
            probe.record_slice_mode(physical_root, "bytewise")
    if len(data) != wanted:
        raise AdbIOError(f"short remote slice for {configured}: {len(data)} != {wanted}")
    return data


async def _source_chunks(source: LocalSource) -> AsyncIterator[bytes]:
    """Yield bounded local source chunks until EOF."""
    while True:
        chunk = await source.read(_CHUNK)
        if not chunk:
            return
        yield chunk


async def _create_staging_directory(gateway: AdbGateway, parent: PurePosixPath) -> PurePosixPath:
    """Create a unique operation-owned staging directory beside the target."""
    for _ in range(4):
        candidate = parent / f".syncope-{uuid4().hex}"
        try:
            created = await make_directory(gateway, str(candidate))
        except BaseException:
            with contextlib.suppress(AdbDeviceError):
                await remove_directory(gateway, str(candidate))
            raise
        if created:
            return candidate
        if await gateway.stat(str(candidate)) is None:
            raise AdbIOError(f"could not create a staging directory under {parent}")
    raise AdbIOError(f"could not allocate a unique staging directory under {parent}")


async def _cleanup_staging(gateway: AdbGateway, directory: PurePosixPath, payload: PurePosixPath) -> None:
    """Best-effort removal of the exact staging objects owned by one upload."""
    with contextlib.suppress(AdbDeviceError):
        await remove_file(gateway, str(payload))
    with contextlib.suppress(AdbDeviceError):
        await remove_directory(gateway, str(directory))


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


async def remove(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    location: DeviceLocation,
    expected: FilePrecondition,
    probe: CapabilityProbe,
) -> None:
    """Verify the observed file and unlink it in one shell procedure."""
    configured, physical_root, physical = await _resolve(gateway, device, path_map, location, probe)
    await probe.require_tool("stat")
    await probe.require_tool("rm")
    observed = await _regular_leaf(gateway, physical_root, physical)
    _check_remote_precondition(observed, expected, str(configured))
    try:
        code = await remove_checked(gateway, str(physical), observed)
    except asyncio.CancelledError:
        raise AdbUncertainMutationError(
            f"delete was cancelled after the remove request was sent: {configured}",
            operation="remove",
            path=str(physical),
            stage="unlink",
        ) from None
    except AdbTransportError as error:
        raise AdbUncertainMutationError(
            f"delete transport failed after the remove request was sent: {configured}",
            operation="remove",
            path=str(physical),
            stage="unlink",
        ) from error
    if code == 2:
        raise AdbNotFoundError(f"path does not exist: {configured}")
    if code == 3:
        raise AdbPreconditionError(f"remote file changed before deletion: {configured}")
    if code == 4:
        raise AdbNotAFileError(f"target is no longer a regular file: {configured}")
    if code == 5:
        raise AdbUncertainMutationError(
            f"unlink failed after the request was sent: {configured}",
            operation="remove",
            path=str(physical),
            stage="unlink",
        )
    if code != 0:
        raise AdbUncertainMutationError(
            f"unlink returned an unknown status: {configured}",
            operation="remove",
            path=str(physical),
            stage="unlink",
        )
    try:
        remaining = await gateway.stat(str(physical))
    except asyncio.CancelledError:
        raise AdbUncertainMutationError(
            f"delete verification was cancelled after unlink: {configured}",
            operation="remove",
            path=str(physical),
            stage="verify",
        ) from None
    except AdbTransportError as error:
        raise AdbUncertainMutationError(
            f"delete transport failed during verification: {configured}",
            operation="remove",
            path=str(physical),
            stage="verify",
        ) from error
    if remaining is not None:
        raise AdbUncertainMutationError(
            f"deleted file is still present: {configured}",
            operation="remove",
            path=str(physical),
            stage="verify",
        )


async def link(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    source: DeviceLocation,
    target: DeviceLocation,
    expected: FilePrecondition,
    probe: CapabilityProbe,
) -> None:
    """Create a hard link between two configured Android locations.

    Both sides are validated against the same configured roots. The source is
    re-checked against its observation and the target must be absent. A failed
    link after the shell request was sent is an uncertain mutation; an
    unsupported filesystem is a typed capability error.
    """
    if source.device_id != device.device_id or target.device_id != device.device_id:
        raise AdbConfigurationError("hard-link endpoints must belong to the selected device")
    if source == target:
        raise AdbConfigurationError("hard-link source and target must differ")
    configured_source, source_root, physical_source = await _resolve(gateway, device, path_map, source, probe)
    configured_target, target_root, physical_target = await _resolve(gateway, device, path_map, target, probe)
    if source_root != target_root:
        raise AdbUnsafePathError("hard-link endpoints must share one configured root")
    await probe.require_tool("ln")
    observed = await _regular_leaf(gateway, source_root, physical_source)
    _check_remote_precondition(observed, expected, str(configured_source))
    await ensure_parent_chain(gateway, target_root, physical_target, create=False)
    if await gateway.stat(str(physical_target)) is not None:
        raise AdbAlreadyExistsError(f"target already exists: {configured_target}")
    capabilities = await probe.mutation(physical_target.parent)
    if not capabilities.hardlink_ok:
        raise AdbUnsupportedCapabilityError("target filesystem does not support hard links")
    try:
        result = await hardlink(gateway, str(physical_source), str(physical_target))
    except asyncio.CancelledError:
        raise AdbUncertainMutationError(
            f"hard-link was cancelled after the request was sent: {configured_target}",
            operation="link",
            path=str(physical_target),
            stage="link",
        ) from None
    except AdbTransportError as error:
        raise AdbUncertainMutationError(
            f"hard-link transport failed after the request was sent: {configured_target}",
            operation="link",
            path=str(physical_target),
            stage="link",
        ) from error
    if result.status != 0:
        output = result.output.decode("utf-8", "replace").casefold()
        if "file exists" in output or "already exists" in output:
            raise AdbAlreadyExistsError(f"target already exists: {configured_target}")
        raise AdbUnsupportedCapabilityError(
            f"hard-link is not supported for {configured_target}: {output.strip() or 'unknown error'}"
        )
    final = await gateway.stat(str(physical_target))
    if (
        final is None
        or not final.is_regular
        or final.size != observed.size
        or final.mtime != observed.mtime
        or (final.dev, final.ino) != (observed.dev, observed.ino)
    ):
        raise AdbUncertainMutationError(
            f"hard-link could not be verified: {configured_target}",
            operation="link",
            path=str(physical_target),
            stage="verify",
        )
