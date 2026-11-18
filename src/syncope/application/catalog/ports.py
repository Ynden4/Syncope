"""Application-owned ports of the catalog ingestion slice (ADR-0027).

Metadata, hashing and temporary-file handling are hidden behind one per-file
session: a Windows reader keeps a verified handle open, while an Android reader
pulls the file once into a private temporary path. The application never
imports mutagen, SQLAlchemy, ADB or Win32.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Protocol

from syncope.application.dto.catalog import CatalogScanOutcome
from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.tasks import CatalogTaskContext, CatalogTaskProgress, TaskId
from syncope.domain.catalog.models import AudioFileObservation, HashOutcome, MetadataResult
from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.tracks.models import Track
from syncope.domain.tracks.protocols import TrackRepositoryProtocol

if TYPE_CHECKING:
    from syncope.application.tasks.ports import TaskJournalProtocol


class CatalogFileSessionProtocol(Protocol):
    """One opened file; metadata and hashes are bounded independent results."""

    async def metadata(self) -> MetadataResult:
        """Parse tags, duration and format without writing to the file."""
        ...

    async def hashes(self, *, fast_hash_bytes: int | None, full_hash_enabled: bool) -> HashOutcome:
        """Compute configured content hashes; failures never erase metadata."""
        ...


class CatalogFileReaderProtocol(Protocol):
    """Device-kind-specific reader with an explicit cleanup boundary."""

    def open_session(
        self,
        observation: AudioFileObservation,
        *,
        max_file_bytes: int,
    ) -> AbstractAsyncContextManager[CatalogFileSessionProtocol]:
        """Open one file for metadata and hashing; cleanup is guaranteed on exit."""
        ...

    async def aclose(self) -> None:
        """Remove private temporary state owned by this reader."""
        ...


type CatalogReaderFactory = Callable[[DeviceEntry, BaseDevice], CatalogFileReaderProtocol]


class CatalogRepositoryProtocol(Protocol):
    """Batch catalog repository; never commits on its own."""

    async def lookup_locations(self, keys: Sequence[tuple[DeviceId, str]]) -> Mapping[tuple[str, str], Track]:
        """Map physical keys to owning tracks, including soft-deleted tracks."""
        ...

    async def apply_batch(self, created: Sequence[Track], updated: Sequence[Track]) -> None:
        """Insert new tracks and update existing tracks/observations in place."""
        ...


class CatalogUnitOfWorkProtocol(Protocol):
    """One transaction exposing tracks, the journal and catalog observations."""

    tracks: TrackRepositoryProtocol
    tasks: TaskJournalProtocol
    catalog: CatalogRepositoryProtocol

    async def __aenter__(self) -> CatalogUnitOfWorkProtocol: ...

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


type CatalogUnitOfWorkFactory = Callable[[], CatalogUnitOfWorkProtocol]


class CatalogExecutorProtocol(Protocol):
    """Catalog scan body consumed by the task manager."""

    def context(self, entry: DeviceEntry) -> CatalogTaskContext:
        """Frozen effective context for the journal."""
        ...

    async def execute(
        self,
        entry: DeviceEntry,
        device: BaseDevice,
        *,
        task_id: TaskId,
        on_progress: Callable[[CatalogTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> CatalogScanOutcome:
        """Enumerate one device, process eligible files and commit durable batches."""
        ...
