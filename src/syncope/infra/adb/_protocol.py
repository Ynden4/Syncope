"""Typed ADB gateway protocol and remote observation values."""

from __future__ import annotations

import stat
from collections.abc import AsyncIterable, AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from syncope.infra.adb._time import epoch_to_datetime
from syncope.infra.adb.errors import AdbDeviceError, AdbProtocolError

MAX_SYNC_PATH = 1024
_MAX_EPOCH_SECONDS = 253_402_300_799


@dataclass(frozen=True, slots=True)
class RemoteStat:
    """Numeric facts observed on Android without naive datetime conversion."""

    mode: int
    size: int
    mtime: int
    dev: int | None = None
    ino: int | None = None

    @property
    def modified_at(self) -> datetime:
        """Whole-second aware UTC timestamp."""
        if not 0 <= self.mtime <= _MAX_EPOCH_SECONDS:
            raise AdbProtocolError(f"remote timestamp is outside the supported range: {self.mtime}")
        return epoch_to_datetime(self.mtime)

    @property
    def is_regular(self) -> bool:
        """Whether the object is a regular file."""
        return stat.S_ISREG(self.mode)

    @property
    def is_directory(self) -> bool:
        """Whether the object is a directory."""
        return stat.S_ISDIR(self.mode)

    @property
    def is_symlink(self) -> bool:
        """Whether the object is a symbolic link."""
        return stat.S_ISLNK(self.mode)


@dataclass(frozen=True, slots=True)
class RemoteDirEntry:
    """One directory entry with numeric facts read from the sync stream."""

    name: str
    stat: RemoteStat


@dataclass(frozen=True, slots=True)
class DirectoryListing:
    """Directory entries plus an explicit coverage statement.

    ``DONE`` terminates the sync response but does not prove that ``opendir``
    and every ``readdir`` call succeeded. A listing is therefore never promoted
    to complete by the transport alone.
    """

    entries: tuple[RemoteDirEntry, ...]
    complete: bool = False
    reason: str | None = None
    error: AdbDeviceError | None = None


@dataclass(frozen=True, slots=True)
class ShellResult:
    """Raw shell bytes and a separately verified exit status."""

    output: bytes
    status: int | None


class AdbGateway(Protocol):
    """Narrow transport protocol used by the Android device adapter."""

    async def features(self) -> frozenset[str]:
        """Device feature flags reported by the ADB server."""

    async def stat(self, path: str) -> RemoteStat | None:
        """Observe one path; ``None`` means confirmed absence."""

    async def listdir(self, path: str) -> DirectoryListing | None:
        """List a directory; ``None`` means confirmed absence."""

    def recv(self, path: str) -> AsyncIterator[bytes]:
        """Stream regular-file contents."""

    async def send(self, path: str, chunks: AsyncIterable[bytes], *, mode: int, mtime: int) -> None:
        """Stream bytes to a remote path with an explicit timestamp."""

    async def shell_bounded(
        self,
        command: str,
        *,
        timeout: float,
        max_bytes: int,
    ) -> ShellResult:
        """Run one bounded shell command and parse its exit status."""

    async def shell(
        self,
        command: str,
        *,
        timeout: float | None = None,
        expect_status: bool = True,
    ) -> ShellResult:
        """Run one shell command and optionally parse its exit status."""

    async def close(self) -> None:
        """Release resources held by the gateway."""
