"""Repository port for tracks (ADR-0018, ADR-0019)."""

from collections.abc import Sequence
from typing import Protocol

from syncope.domain.tracks.filters import TrackQuery
from syncope.domain.tracks.models import Track, TrackId, TrackList


class TrackRepositoryProtocol(Protocol):
    """Contract of track persistence.

    Queries go through `find` with a validated TrackQuery (empty criteria
    return live tracks); mutations are explicit methods. Implementations
    translate the filters into storage queries (ADR-0018).
    """

    async def find(self, query: TrackQuery) -> TrackList:
        """Apply validated query; never ignore unknown criteria or execute regex unbounded."""
        ...

    async def add_tracks(self, tracks: Sequence[Track]) -> None:
        """Insert by unique stable ID; duplicate IDs fail, meta-hashes are non-unique."""
        ...

    async def save_tracks(self, tracks: Sequence[Track]) -> None:
        """Update existing IDs, including metadata/presence; missing IDs fail."""
        ...

    async def remove_tracks(self, track_ids: Sequence[TrackId]) -> None:
        """Idempotent soft delete: set is_deleted; never delete rows or device files.

        Methods participate in the caller's UnitOfWork and never commit on their
        own. The application commits DB state plus task journal atomically before
        external file I/O. Queries return detached domain objects.
        """
        ...
