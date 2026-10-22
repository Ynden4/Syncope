"""Port contract for storage node transports (variant A: thin descriptor + rich port)."""

from abc import ABC, abstractmethod
from collections.abc import Iterable, Sequence
from pathlib import Path

from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import DeviceLocation, RelativePath
from syncope.domain.snapshots.models import DeviceSnapshot


class BaseDevice(ABC):
    """Contract of a storage node transport (ADR-0008).

    Concrete implementations (`WindowsDevice`, `AndroidDevice`) live in
    `syncope.infra`; application services receive them via the constructor.
    """

    @property
    @abstractmethod
    def device_id(self) -> DeviceId:
        """Identifier of the underlying device."""

    @abstractmethod
    async def scan(self, path: RelativePath) -> Sequence[DeviceLocation]:
        """List files under a library-relative path (a subtree of one slot root)."""

    @abstractmethod
    async def full_scan(self) -> Sequence[DeviceLocation]:
        """List all files under the device roots, skipping excluded folders."""

    @abstractmethod
    async def exists(self, location: DeviceLocation) -> bool:
        """Tell whether a file exists on the device."""

    @abstractmethod
    async def push(self, local: Path, location: DeviceLocation) -> None:
        """Upload a local file to the device."""

    @abstractmethod
    async def pull(self, location: DeviceLocation, local: Path) -> None:
        """Download a file from the device to a local path."""

    @abstractmethod
    async def remove(self, location: DeviceLocation) -> None:
        """Delete a file on the device."""

    @abstractmethod
    async def read_slice(self, location: DeviceLocation, offset: int, size: int) -> bytes:
        """Read a byte slice for hashing (caching pool, ADR-0008)."""

    @abstractmethod
    async def take_snapshot(self) -> DeviceSnapshot:
        """Observe all roots; record roots/exclusions and set complete only on success."""

    @abstractmethod
    async def take_snapshot_for(self, locations: Iterable[DeviceLocation]) -> DeviceSnapshot:
        """Use LOCATIONS scope containing every requested path, including absent files.

        Never compare this observation against a LIBRARY snapshot. All file
        operations must verify resolved containment and reject symlinks/junctions;
        lexical domain validation alone is not a filesystem security boundary.
        """
