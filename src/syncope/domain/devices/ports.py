from abc import ABC, abstractmethod
from collections.abc import Sequence
from pathlib import Path

from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import DeviceLocation, RelativePath


class BaseDevice(ABC):
    """Contract of a storage node transport (ADR-0008).

    Concrete implementations (`WindowsDevice`, `AndroidDevice`) live in `syncope.infra`.
    """

    @property
    @abstractmethod
    def device_id(self) -> DeviceId:
        """Identifier of the underlying device."""

    @abstractmethod
    async def scan(self, path: RelativePath) -> Sequence[DeviceLocation]:
        """List files under a library-relative path."""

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
