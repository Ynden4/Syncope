"""Transaction boundary consumed by application services, implemented by db."""

from typing import Protocol, Self

from syncope.domain.playlists.protocols import PlaylistRepositoryProtocol
from syncope.domain.tracks.protocols import TrackRepositoryProtocol


class UnitOfWorkProtocol(Protocol):
    """One transaction; exit without commit rolls back, including on cancellation."""

    tracks: TrackRepositoryProtocol
    playlists: PlaylistRepositoryProtocol

    async def __aenter__(self) -> Self: ...

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None: ...

    async def commit(self) -> None:
        """Commit all repositories together; failure must not leave a partial commit."""
        ...

    async def rollback(self) -> None:
        """Discard pending changes; safe to call repeatedly."""
        ...
