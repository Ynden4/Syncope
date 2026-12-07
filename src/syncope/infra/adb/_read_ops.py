"""Read-only Android file operations."""

from __future__ import annotations

from syncope.domain.devices.models import Device
from syncope.domain.paths.models import DeviceLocation
from syncope.infra.adb._capabilities import CapabilityProbe
from syncope.infra.adb._client import AdbGateway
from syncope.infra.adb._operations_support import _regular_leaf, _resolve
from syncope.infra.adb._paths import (
    AndroidPathMap,
    ensure_parent_chain,
    verify_root,
)
from syncope.infra.adb._shell import (
    dd_slice,
)
from syncope.infra.adb.errors import (
    AdbConfigurationError,
    AdbIOError,
    AdbNotAFileError,
    AdbNotFoundError,
    AdbUnsafePathError,
)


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
