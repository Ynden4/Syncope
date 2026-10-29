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
    hardlink,
    make_directory,
    probe_capabilities,
    probe_dd,
    probe_mtime,
    probe_stat_format,
    quote,
    remove_directory,
    remove_file,
    stat_path,
)
from syncope.infra.adb.errors import (
    AdbDeviceError,
    AdbNotADirectoryError,
    AdbRootUnavailableError,
    AdbUnsupportedCapabilityError,
)

_PROBE_MTIME = 1_600_000_000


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
                required = missing.intersection({"stat", "readlink"})
                if required:
                    self._base_error = AdbUnsupportedCapabilityError(
                        f"device lacks required shell tools: {', '.join(sorted(required))}"
                    )
                    raise self._base_error
                if not await probe_stat_format(self._gateway, "/"):
                    self._base_error = AdbUnsupportedCapabilityError(
                        "device stat does not support numeric observation formats"
                    )
                    raise self._base_error
                features = await self._gateway.features()
                if "stat_v2" not in features:
                    self._base_error = AdbUnsupportedCapabilityError(
                        "device lacks 64-bit sync stat/list support (stat_v2)"
                    )
                    raise self._base_error
                self._base = missing
            if self._base.intersection({"stat", "readlink"}):
                raise AdbUnsupportedCapabilityError("device lacks required shell tools")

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
        link = directory / "link"
        exclusive = directory / "exclusive"
        try:
            await self._gateway.send(
                str(probe),
                _single_chunk(b"01234567"),
                mode=0o600,
                mtime=_PROBE_MTIME,
            )
            dd_ok, fast_dd = await probe_dd(self._gateway, str(probe))
            mtime_ok = await probe_mtime(self._gateway, str(probe), _PROBE_MTIME)
            hardlink_ok = False
            first = await hardlink(self._gateway, str(probe), str(link))
            if first.status == 0:
                probe_stat = await stat_path(self._gateway, str(probe))
                link_stat = await stat_path(self._gateway, str(link))
                second = await hardlink(self._gateway, str(probe), str(link))
                hardlink_ok = (
                    probe_stat is not None
                    and link_stat is not None
                    and (probe_stat.dev, probe_stat.ino) == (link_stat.dev, link_stat.ino)
                    and second.status != 0
                )
            exclusive_ok = await self._probe_exclusive_copy(probe, exclusive)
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
                await remove_file(self._gateway, str(link))
                await remove_file(self._gateway, str(exclusive))
                await remove_directory(self._gateway, str(directory))
            except AdbDeviceError:
                pass

    async def _exclusive_create(self, path: PurePosixPath) -> bool:
        """Probe exclusive creation with shell noclobber semantics."""
        result = await self._gateway.shell(f"( set -C; : > {quote(str(path))} ) 2>/dev/null")
        return result.status == 0

    async def _probe_exclusive_copy(self, source: PurePosixPath, target: PurePosixPath) -> bool:
        """Probe exclusive create plus copy through the opened descriptor."""
        script = (
            f"if ( set -C; : > {quote(str(target))} ) 2>/dev/null; then "
            f"if exec 3>> {quote(str(target))}; then "
            f"if cat {quote(str(source))} >&3; then exec 3>&-; true; else exec 3>&-; false; fi; "
            "else false; fi; "
            "else false; fi"
        )
        first = await self._gateway.shell(script)
        if first.status != 0:
            return False
        observed = await stat_path(self._gateway, str(target))
        if observed is None or not observed.is_regular or observed.size != 8:
            return False
        second = await self._gateway.shell(f"( set -C; : > {quote(str(target))} ) 2>/dev/null")
        return second.status != 0
