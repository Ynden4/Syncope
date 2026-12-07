"""Android playlist rename primitives."""

from __future__ import annotations

from pathlib import PurePosixPath

from syncope.domain.playlists.errors import PlaylistPublishRejected
from syncope.infra.adb._client import AdbGateway, ShellResult
from syncope.infra.adb._shell import (
    quote,
)


async def rename_without_copy(gateway: AdbGateway, staging: PurePosixPath, target: PurePosixPath) -> ShellResult:
    """Run one fixed GNU-style no-copy exact-destination rename command."""
    command = f"mv --no-copy -fT -- {quote(str(staging))} {quote(str(target))}"
    return await gateway.shell(command)


async def rename_toybox(gateway: AdbGateway, staging: PurePosixPath, target: PurePosixPath) -> ShellResult:
    """Run Toybox's exact-destination move; the inode check proves no-copy."""
    command = f"mv -fT -- {quote(str(staging))} {quote(str(target))}"
    return await gateway.shell(command)


async def _rename(gateway: AdbGateway, staging: PurePosixPath, target: PurePosixPath, mode: str) -> ShellResult:
    if mode == "gnu-no-copy":
        return await rename_without_copy(gateway, staging, target)
    if mode == "toybox":
        return await rename_toybox(gateway, staging, target)
    raise PlaylistPublishRejected(f"unknown Android rename mode: {mode!r}")
