"""Repository port for playlists (ADR-0018, ADR-0019)."""

from collections.abc import Sequence
from typing import Protocol

from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.filters import PlaylistQuery
from syncope.domain.playlists.models import Playlist, PlaylistId


class PlaylistRepositoryProtocol(Protocol):
    """Contract of playlist persistence.

    Queries go through `find` with a validated PlaylistQuery (empty criteria
    return all copies); mutations are explicit methods. Implementations
    translate the filters into storage queries (ADR-0018).
    """

    async def find(self, query: PlaylistQuery) -> Sequence[Playlist]:
        """Apply validated criteria; sort ties by device/location, bound regex work."""
        ...

    async def find_id_by_location(self, location: DeviceLocation) -> PlaylistId | None:
        """Look up the stable identity of the copy at one physical location."""
        ...

    async def add_playlists(self, playlists: Sequence[Playlist]) -> None:
        """Insert by unique stable `PlaylistId`; duplicate IDs fail.

        A `location` is a separate unique physical key: adding two copies with
        the same platform-normalized location but different IDs is a conflict,
        not a merge.
        """
        ...

    async def save_playlists(self, playlists: Sequence[Playlist]) -> None:
        """Update existing entities by stable `PlaylistId`; missing IDs fail.

        `location` may move only when the target physical key is free. Changing
        a name or track list does not change the identity.
        """
        ...

    async def remove_playlists(self, playlist_ids: Sequence[PlaylistId]) -> None:
        """Idempotently remove catalog entities by stable ID, never physical files.

        Missing IDs are ignored; repeated IDs are processed once. All mutations
        participate in the application UnitOfWork; implementations never commit
        independently. File writes happen after journaling intent.
        """
        ...
