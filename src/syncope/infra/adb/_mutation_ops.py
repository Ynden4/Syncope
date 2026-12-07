"""Android unlink and hard-link operations."""

from __future__ import annotations

import asyncio

from syncope.domain.devices.models import Device
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.infra.adb._capabilities import CapabilityProbe
from syncope.infra.adb._client import AdbGateway
from syncope.infra.adb._operations_support import _check_remote_precondition, _regular_leaf, _resolve
from syncope.infra.adb._paths import (
    AndroidPathMap,
    ensure_parent_chain,
)
from syncope.infra.adb._shell import (
    hardlink,
    remove_checked,
)
from syncope.infra.adb.errors import (
    AdbAlreadyExistsError,
    AdbConfigurationError,
    AdbNotAFileError,
    AdbNotFoundError,
    AdbPreconditionError,
    AdbTransportError,
    AdbUncertainMutationError,
    AdbUnsafePathError,
    AdbUnsupportedCapabilityError,
)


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
