"""Domain models for cross-cutting deletion (Omni-Delete, ADR-0011)."""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Self

from syncope.domain.deletion.errors import InvalidDeletionStepError, UnscannedTrackError
from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.tracks.models import Track


class DeletionStep(StrEnum):
    """Logical stages of Omni-Delete (ADR-0011), in execution order."""

    MARK_DB_DELETED = "mark_db_deleted"
    DELETE_FILE = "delete_file"
    PURGE_PLAYLISTS = "purge_playlists"


class DeletionStepStatus(StrEnum):
    """Lifecycle of a single step; failed steps are retried from the task journal."""

    PENDING = "pending"
    DONE = "done"
    FAILED = "failed"


DeletionTarget = DeviceId | DeviceLocation


@dataclass(slots=True)
class DeletionStepRecord:
    """Status of one step for one target; serializable for the task journal.

    `target` is a `DeviceLocation` for `DELETE_FILE`, a `DeviceId` for
    `PURGE_PLAYLISTS`, and `None` for the database step.
    """

    step: DeletionStep
    target: DeletionTarget | None = None
    status: DeletionStepStatus = DeletionStepStatus.PENDING
    error: str | None = None

    def __post_init__(self) -> None:
        if self.step is DeletionStep.DELETE_FILE:
            if not isinstance(self.target, DeviceLocation):
                raise InvalidDeletionStepError("delete_file step requires a device location target")
        elif self.step is DeletionStep.PURGE_PLAYLISTS:
            if not isinstance(self.target, DeviceId):
                raise InvalidDeletionStepError("purge_playlists step requires a device id target")
        elif self.target is not None:
            raise InvalidDeletionStepError("mark_db_deleted step must not have a target")


@dataclass(slots=True)
class DeletionPlan:
    """Ordered steps of one Omni-Delete operation over a single track.

    The plan carries the track itself and resolves concrete per-device
    locations from it, so deletion works on real file locations and is immune
    to path canonicalization and collision questions (ADR-0011).
    """

    track: Track
    steps: list[DeletionStepRecord] = field(default_factory=list)

    @classmethod
    def for_track(cls, track: Track) -> Self:
        """Build the default plan from the track's known locations.

        Raises `UnscannedTrackError` when the locations are unknown; a track
        present on no device still gets the database mark step. Steps are
        built in deterministic order.
        """
        if track.locations is None:
            raise UnscannedTrackError("cannot plan deletion for a track with unknown locations")
        locations = tuple(sorted(track.locations, key=lambda loc: (loc.device_id.value, loc.raw_path)))
        steps = [DeletionStepRecord(DeletionStep.MARK_DB_DELETED)]
        steps.extend(DeletionStepRecord(DeletionStep.DELETE_FILE, target=location) for location in locations)
        devices = list(dict.fromkeys(location.device_id for location in locations))
        steps.extend(DeletionStepRecord(DeletionStep.PURGE_PLAYLISTS, target=device) for device in devices)
        return cls(track=track, steps=steps)

    @property
    def is_complete(self) -> bool:
        """True when every step is done."""
        return all(record.status is DeletionStepStatus.DONE for record in self.steps)

    @property
    def remaining(self) -> list[DeletionStepRecord]:
        """Steps that are not done yet (pending or failed) — the retry set."""
        return [record for record in self.steps if record.status is not DeletionStepStatus.DONE]
