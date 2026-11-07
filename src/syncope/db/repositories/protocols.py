"""Persistence ports used by repositories (ADR-0018, ADR-0020)."""

from collections.abc import Sequence
from typing import Protocol

from syncope.domain.paths.models import CanonicalPath, DeviceLocation


class LocationResolverProtocol(Protocol):
    """Resolve a canonical path to all device locations it may occupy."""

    def locations_for(self, canonical: CanonicalPath) -> Sequence[DeviceLocation]: ...


class RegexExecutorProtocol(Protocol):
    """Bounded regex evaluation isolated from the event loop and the writer."""

    async def match(self, pattern: str, values: Sequence[str]) -> Sequence[bool]: ...

    async def close(self) -> None: ...
