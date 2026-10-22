"""Repository port for playlists (ADR-0018, ADR-0019)."""

from collections.abc import Sequence
from typing import Protocol

from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.filters import PlaylistQuery
from syncope.domain.playlists.models import Playlist


class PlaylistRepositoryProtocol(Protocol):
    """Contract of playlist persistence.

    Queries go through `find` with a validated PlaylistQuery (empty criteria
    return all copies); mutations are explicit methods. Implementations
    translate the filters into storage queries (ADR-0018).
    """

    async def find(self, query: PlaylistQuery) -> Sequence[Playlist]:
        """Apply validated criteria; sort ties by device/location, bound regex work."""
        ...

    async def add_playlists(self, playlists: Sequence[Playlist]) -> None:
        """Persist new playlists."""
        ...

    async def save_playlists(self, playlists: Sequence[Playlist]) -> None:
        """Update existing copies keyed by device/platform-normalized location."""
        ...

    async def remove_playlists(self, locations: Sequence[DeviceLocation]) -> None:
        """Idempotently remove catalog copies, never physical files.

        All mutations participate in the application UnitOfWork; implementations
        never commit independently. File writes happen after journaling intent.
        """
        ...
