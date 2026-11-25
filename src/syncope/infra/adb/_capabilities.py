"""Capability probes for Android shell and filesystem operations."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import PurePosixPath
from uuid import uuid4

from syncope.infra.adb._client import AdbGateway
from syncope.infra.adb._shell import (
    directory_mode,
    exclusive_publish,
    hardlink,
    make_directory,
    probe_capabilities,
    probe_dd,
    probe_mtime,
    probe_stat_format,
    remove_directory,
    remove_file,
    stat_path,
    symlink,
)
from syncope.infra.adb.errors import (
    AdbDeviceError,
    AdbNotADirectoryError,
    AdbRootUnavailableError,
    AdbUnsupportedCapabilityError,
)

_PROBE_MTIME = 1_600_000_000
_SYMLINK_UNAVAILABLE = (b"not supported", b"not permitted", b"permission denied", b"operation not supported")


def _symlink_unavailable(output: bytes) -> bool:
    """Whether symlink creation is denied by the filesystem, not by a path conflict."""
    text = output.lower()
    return any(marker in text for marker in _SYMLINK_UNAVAILABLE)


@dataclass(frozen=True, slots=True)
class MutationCapabilities:
    """Capabilities observed on one target filesystem."""

    bytewise_dd: bool
    fast_dd: bool
    mtime_ok: bool
    hardlink_ok: bool
    exclusive_ok: bool

    @property
    def can_publish(self) -> bool:
        """Whether some no-overwrite publication method is verified."""
        return self.hardlink_ok or self.exclusive_ok


async def _single_chunk(data: bytes) -> AsyncIterator[bytes]:
    """Yield one probe payload chunk."""
    yield data


class CapabilityProbe:
    """Lazy, cached probes that never touch a read-only scan path."""

    def __init__(self, gateway: AdbGateway) -> None:
        """Create a probe cache for one gateway session."""
        self._gateway = gateway
        self._base: frozenset[str] | None = None
        self._base_error: AdbUnsupportedCapabilityError | None = None
        self._mutation: dict[str, MutationCapabilities] = {}
        self._mutation_errors: dict[str, AdbUnsupportedCapabilityError] = {}
        self._slice_modes: dict[str, str] = {}
        self._lock = asyncio.Lock()

    async def base(self) -> None:
        """Require the read-only shell tools used for root and chain checks."""
        async with self._lock:
            if self._base_error is not None:
                raise self._base_error
            if self._base is None:
                missing = await probe_capabilities(self._gateway)
                required = missing.intersection({"readlink"})
                if required:
                    self._base_error = AdbUnsupportedCapabilityError(
                        f"device lacks required shell tools: {', '.join(sorted(required))}"
                    )
                    raise self._base_error
                features = await self._gateway.features()
                if "stat_v2" not in features:
                    self._base_error = AdbUnsupportedCapabilityError("device lacks 64-bit sync stat support (stat_v2)")
                    raise self._base_error
                if not await probe_stat_format(self._gateway, "/"):
                    self._base_error = AdbUnsupportedCapabilityError(
                        "device root cannot be observed with numeric sync stat"
                    )
                    raise self._base_error
                self._base = missing
            if self._base.intersection({"readlink"}):
                raise AdbUnsupportedCapabilityError("device lacks required shell tools")

    async def require_listing(self) -> None:
        """Require the 64-bit sync listing profile used by library scans."""
        await self.base()
        if "ls_v2" not in await self._gateway.features():
            raise AdbUnsupportedCapabilityError("device lacks 64-bit sync directory listing support (ls_v2)")

    async def require_tool(self, name: str) -> None:
        """Fail explicitly when a required POSIX tool is absent."""
        await self.base()
        if self._base is not None and name in self._base:
            raise AdbUnsupportedCapabilityError(f"device lacks required shell tool: {name}")

    def slice_mode(self, physical_root: PurePosixPath) -> str:
        """Return the last verified dd mode for a target filesystem."""
        return self._slice_modes.get(str(physical_root), "unknown")

    def record_slice_mode(self, physical_root: PurePosixPath, mode: str) -> None:
        """Remember which dd invocation works for a target filesystem."""
        self._slice_modes[str(physical_root)] = mode

    async def mutation(self, physical_directory: PurePosixPath) -> MutationCapabilities:
        """Probe publication and timestamp support on the target filesystem."""
        await self.base()
        observed = await stat_path(self._gateway, str(physical_directory))
        if observed is None:
            raise AdbRootUnavailableError(f"target directory is unavailable: {physical_directory}")
        if not directory_mode(observed.mode):
            raise AdbNotADirectoryError(f"target parent is not a directory: {physical_directory}")
        key = f"dev:{observed.dev}" if observed.dev is not None else str(physical_directory)
        cached = self._mutation.get(key)
        if cached is not None:
            return cached
        error = self._mutation_errors.get(key)
        if error is not None:
            raise error
        async with self._lock:
            cached = self._mutation.get(key)
            if cached is not None:
                return cached
            error = self._mutation_errors.get(key)
            if error is not None:
                raise error
            missing = self._base or frozenset()
            if missing.intersection({"touch", "mkdir", "rm", "rmdir"}):
                error = AdbUnsupportedCapabilityError(f"device lacks mutation tools: {', '.join(sorted(missing))}")
                self._mutation_errors[key] = error
                raise error
            capabilities = await self._probe_mutation(physical_directory)
            if not capabilities.mtime_ok:
                error = AdbUnsupportedCapabilityError("device cannot set and verify file mtimes")
                self._mutation_errors[key] = error
                raise error
            if not capabilities.can_publish:
                error = AdbUnsupportedCapabilityError(
                    "target filesystem supports neither atomic hard-link publication nor exclusive create"
                )
                self._mutation_errors[key] = error
                raise error
            self._mutation[key] = capabilities
            return capabilities

    async def _probe_mutation(self, physical_directory: PurePosixPath) -> MutationCapabilities:
        """Run write/timestamp/publication probes in an owned temporary directory."""
        directory = physical_directory / f".syncope-probe-{uuid4().hex}"
        created = False
        for _ in range(4):
            if await make_directory(self._gateway, str(directory)):
                created = True
                break
            if await stat_path(self._gateway, str(directory)) is None:
                continue
            directory = physical_directory / f".syncope-probe-{uuid4().hex}"
        if not created:
            raise AdbUnsupportedCapabilityError(f"cannot create a probe directory under {physical_directory}")
        probe = directory / "payload"
        hardlink_path = directory / "hardlink"
        symlink_path = directory / "symlink"
        dangling_link = directory / "dangling"
        exclusive = directory / "exclusive"
        zero_target = directory / "zero"
        occupied_directory = directory / "occupied"
        occupied_nested = occupied_directory / "payload"
        try:
            staging_mtime = _PROBE_MTIME + 1
            await self._gateway.send(
                str(probe),
                _single_chunk(b"01234567"),
                mode=0o600,
                mtime=staging_mtime,
            )
            dd_ok, fast_dd = await probe_dd(self._gateway, str(probe))
            mtime_ok = await probe_mtime(self._gateway, str(probe), staging_mtime)
            hardlink_ok = False
            await make_directory(self._gateway, str(occupied_directory))
            first = await hardlink(self._gateway, str(probe), str(hardlink_path))
            if first.status == 0:
                probe_stat = await stat_path(self._gateway, str(probe))
                link_stat = await stat_path(self._gateway, str(hardlink_path))
                second = await hardlink(self._gateway, str(probe), str(hardlink_path))
                occupied = await hardlink(self._gateway, str(probe), str(occupied_directory))
                occupied_nested_stat = await stat_path(self._gateway, str(occupied_nested))
                hardlink_ok = (
                    probe_stat is not None
                    and link_stat is not None
                    and (probe_stat.dev, probe_stat.ino) == (link_stat.dev, link_stat.ino)
                    and second.status != 0
                    and occupied.status != 0
                    and occupied_nested_stat is None
                )
            exclusive_ok = await self._probe_exclusive_copy(
                probe,
                exclusive,
                symlink_path,
                dangling_link,
                zero_target,
            )
            return MutationCapabilities(
                bytewise_dd=dd_ok,
                fast_dd=fast_dd,
                mtime_ok=mtime_ok,
                hardlink_ok=hardlink_ok,
                exclusive_ok=exclusive_ok,
            )
        finally:
            try:
                await remove_file(self._gateway, str(probe))
                await remove_file(self._gateway, str(hardlink_path))
                await remove_file(self._gateway, str(symlink_path))
                await remove_file(self._gateway, str(dangling_link))
                await remove_file(self._gateway, str(directory / "dangling-target"))
                await remove_file(self._gateway, str(exclusive))
                await remove_file(self._gateway, str(zero_target))
                await remove_file(self._gateway, str(occupied_nested))
                await remove_directory(self._gateway, str(occupied_directory))
                await remove_file(self._gateway, str(directory / "-"))
                await remove_directory(self._gateway, str(directory))
            except AdbDeviceError:
                pass

    async def _probe_exclusive_copy(
        self,
        source: PurePosixPath,
        target: PurePosixPath,
        link: PurePosixPath,
        dangling_link: PurePosixPath,
        zero_target: PurePosixPath,
    ) -> bool:
        """Probe the exact exclusive-publication primitive in an owned directory.

        The probe checks exclusive creation, an existing regular target, a
        symlink target, unchanged foreign content/mtime and the real ``mtime=0``
        value. A replacement of the final name after open is covered by the
        deterministic integration suite instead of touching a user target.
        When the target filesystem refuses symlink creation to the transport
        (Android emulated storage), the symlink case is not applicable and is
        skipped; the regular-target and mtime checks still gate publication.
        """
        code = await exclusive_publish(
            self._gateway,
            str(source),
            str(target),
            size=8,
            mtime=_PROBE_MTIME,
        )
        if code != 0:
            return False
        observed = await stat_path(self._gateway, str(target))
        if observed is None or not observed.is_regular or observed.size != 8 or observed.mtime != _PROBE_MTIME:
            return False
        code = await exclusive_publish(
            self._gateway,
            str(source),
            str(target),
            size=8,
            mtime=_PROBE_MTIME,
        )
        if code != 1:
            return False
        repeated = await stat_path(self._gateway, str(target))
        if repeated != observed:
            return False
        link_result = await symlink(self._gateway, str(source), str(link))
        if link_result.status == 0:
            source_before = await stat_path(self._gateway, str(source))
            code = await exclusive_publish(
                self._gateway,
                str(source),
                str(link),
                size=8,
                mtime=_PROBE_MTIME,
            )
            if code != 1:
                return False
            link_observed = await stat_path(self._gateway, str(link))
            source_after = await stat_path(self._gateway, str(source))
            if link_observed is None or not link_observed.is_symlink or source_after != source_before:
                return False
            missing = dangling_link.parent / "dangling-target"
            if (await symlink(self._gateway, str(missing), str(dangling_link))).status != 0:
                return False
            code = await exclusive_publish(
                self._gateway,
                str(source),
                str(dangling_link),
                size=8,
                mtime=_PROBE_MTIME,
            )
            if code != 1 or await stat_path(self._gateway, str(missing)) is not None:
                return False
        elif not _symlink_unavailable(link_result.output):
            return False
        code = await exclusive_publish(
            self._gateway,
            str(source),
            str(zero_target),
            size=8,
            mtime=0,
        )
        if code != 0:
            return False
        zero = await stat_path(self._gateway, str(zero_target))
        return zero is not None and zero.is_regular and zero.size == 8 and zero.mtime == 0
