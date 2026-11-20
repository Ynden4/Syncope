"""Application-owned ports of the playlist ingestion slice.

The reader returns whole verified bytes or a typed error; parsing and lexical
resolution stay in the domain and application layers. The unit of work exposes
the existing catalog lookup plus focused playlist read methods.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Protocol, Self

from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.playlists import (
    PlaylistCursor,
    PlaylistDetails,
    PlaylistPage,
    PlaylistScanOutcome,
)
from syncope.application.dto.tasks import PlaylistTaskContext, PlaylistTaskProgress, TaskId
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.models import PlaylistId
from syncope.domain.playlists.protocols import PlaylistRepositoryProtocol
from syncope.domain.tracks.models import Track

if TYPE_CHECKING:
    from syncope.application.tasks.ports import TaskJournalProtocol


class PlaylistFileReaderProtocol(Protocol):
    """Read one verified playlist file and release private state."""

    async def read(
        self,
        location: DeviceLocation,
        expected: FilePrecondition,
        *,
        max_bytes: int,
    ) -> bytes:
        """Return the whole file only when it still matches `expected`."""
        ...

    async def aclose(self) -> None:
        """Remove private temporary state owned by this reader."""
        ...


type PlaylistReaderFactory = Callable[[DeviceEntry, BaseDevice], PlaylistFileReaderProtocol]


class PlaylistCatalogLookupProtocol(Protocol):
    """Narrow catalog lookup reused by playlist entry resolution."""

    async def lookup_locations(self, keys: Sequence[tuple[DeviceId, str]]) -> Mapping[tuple[str, str], Track]:
        """Map physical keys to owning tracks, including soft-deleted tracks."""
        ...


class PlaylistReadRepositoryProtocol(Protocol):
    """Focused read queries; never eager-loads tracks or entries for listings."""

    async def list_page(
        self,
        *,
        device_id: DeviceId | None,
        limit: int,
        cursor: PlaylistCursor | None,
    ) -> PlaylistPage:
        """Stable PlaylistId ASC pagination with SQL track counts."""
        ...

    async def get_details(self, playlist_id: PlaylistId) -> PlaylistDetails | None:
        """One header plus ordered `(position, track_id)` entries, or `None`."""
        ...


class PlaylistUnitOfWorkProtocol(Protocol):
    """One transaction exposing playlists, focused reads and the journal."""

    playlists: PlaylistRepositoryProtocol
    playlist_reads: PlaylistReadRepositoryProtocol
    catalog: PlaylistCatalogLookupProtocol
    tasks: TaskJournalProtocol

    async def __aenter__(self) -> Self: ...

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


type PlaylistUnitOfWorkFactory = Callable[[], PlaylistUnitOfWorkProtocol]


class PlaylistExecutorProtocol(Protocol):
    """Playlist scan body consumed by the task manager."""

    def context(self, entry: DeviceEntry) -> PlaylistTaskContext:
        """Frozen effective context for the journal."""
        ...

    async def execute(
        self,
        entry: DeviceEntry,
        device: BaseDevice,
        *,
        task_id: TaskId,
        on_progress: Callable[[PlaylistTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> PlaylistScanOutcome:
        """Enumerate one device, import supported playlists and commit checkpoints."""
        ...


__all__ = [
    "PlaylistCatalogLookupProtocol",
    "PlaylistExecutorProtocol",
    "PlaylistFileReaderProtocol",
    "PlaylistReadRepositoryProtocol",
    "PlaylistReaderFactory",
    "PlaylistUnitOfWorkFactory",
    "PlaylistUnitOfWorkProtocol",
]
