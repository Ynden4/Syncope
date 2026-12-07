"""Thin typed gateway over ADB protocol primitives.

The concrete gateway lives in `_gateway`; this module keeps the historical
import surface for device adapters and tests.
"""

from __future__ import annotations

from syncope.infra.adb._gateway import AsyncAdbGateway
from syncope.infra.adb._protocol import (
    MAX_SYNC_PATH,
    AdbGateway,
    DirectoryListing,
    RemoteDirEntry,
    RemoteStat,
    ShellResult,
)

__all__ = [
    "MAX_SYNC_PATH",
    "AdbGateway",
    "AsyncAdbGateway",
    "DirectoryListing",
    "RemoteDirEntry",
    "RemoteStat",
    "ShellResult",
]
