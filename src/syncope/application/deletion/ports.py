"""Application-owned contracts used by deletion planning and execution."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, Self

from syncope.application.deletion.models import (
    DeletionArtifact,
    DeletionStepRecord,
    DeletionStepState,
)
from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.tasks import MatchingTaskProgress, TaskId
from syncope.application.matching.ports import MatchingOutcome, MatchingPreparation
from syncope.application.playlists.ports import PlaylistReadRepositoryProtocol
from syncope.domain.devices.models import DeviceId
from syncope.domain.playlists.models import PlaylistId
from syncope.domain.playlists.protocols import PlaylistRepositoryProtocol
from syncope.domain.tracks.models import TrackId
from syncope.domain.tracks.protocols import TrackRepositoryProtocol


class DeletionRepositoryProtocol(Protocol):
    async def save(self, artifact: DeletionArtifact) -> None: ...

    async def load(self, plan_id: str) -> DeletionArtifact | None: ...

    async def is_started(self, plan_id: str) -> bool: ...

    async def start(self, plan_id: str) -> bool: ...

    async def transition(
        self,
        plan_id: str,
        index: int,
        expected: DeletionStepState,
        updated: DeletionStepState,
        code: str | None = None,
    ) -> None: ...

    async def recover(self, plan_id: str, *, code: str = "executor_lost") -> int: ...

    async def list_steps(self, plan_id: str) -> tuple[DeletionStepRecord, ...]: ...

    async def hard_delete_tracks(self, track_ids: tuple[TrackId, ...]) -> int: ...


class DeletionUnitOfWorkProtocol(Protocol):
    deletion: DeletionRepositoryProtocol
    tracks: TrackRepositoryProtocol
    playlists: PlaylistRepositoryProtocol
    playlist_reads: PlaylistReadRepositoryProtocol

    async def __aenter__(self) -> Self: ...

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


type DeletionUnitOfWorkFactory = Callable[[], DeletionUnitOfWorkProtocol]


class DeletionMatchingProtocol(Protocol):
    def prepare(self, local: DeviceEntry, remote: DeviceEntry, pair_id: str | None) -> MatchingPreparation: ...

    async def execute(
        self,
        preparation: MatchingPreparation,
        *,
        task_id: TaskId,
        on_progress: Callable[[MatchingTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> MatchingOutcome: ...

    @property
    def policy_fingerprint(self) -> str: ...


class DeletionPlannerProtocol(Protocol):
    async def plan_omni_track(
        self,
        track_id: TrackId,
        *,
        matched_copies: str | None = None,
        matching_min_score: float | None = None,
        playlist_unsupported: str | None = None,
        allow_offline_playlists: bool = False,
    ) -> DeletionArtifact: ...

    async def plan_track_device(
        self, track_id: TrackId, device_id: DeviceId, raw_path: str | None
    ) -> DeletionArtifact: ...

    async def plan_playlist_device(self, playlist_id: PlaylistId) -> DeletionArtifact: ...

    def device_fingerprint_for(self, artifact: DeletionArtifact) -> str: ...

    def deletion_fingerprint_for(
        self,
        matched_copies: str,
        matching_min_score: float | None,
        playlists_purge: bool,
        playlists_unsupported: str,
        allow_offline: bool,
    ) -> str: ...

    async def matching_fingerprint_for(
        self, artifact: DeletionArtifact, matched_copies: str, matching_min_score: float | None
    ) -> str | None: ...

    @property
    def policy_matching_min_score(self) -> float | None: ...


__all__ = [
    "DeletionMatchingProtocol",
    "DeletionPlannerProtocol",
    "DeletionRepositoryProtocol",
    "DeletionUnitOfWorkFactory",
    "DeletionUnitOfWorkProtocol",
]
