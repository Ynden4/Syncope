"""Domain models for cross-cutting deletion (Omni-Delete, ADR-0011)."""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Self

from syncope.domain.deletion.errors import InvalidDeletionStepError, UnscannedTrackError
from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.tracks.models import Track, TrackId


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

    def __setattr__(self, name: str, value: object) -> None:
        if name in {"step", "target"} and hasattr(self, name):
            raise AttributeError("planned step and target cannot be reassigned")
        object.__setattr__(self, name, value)

    def __post_init__(self) -> None:
        if self.step is DeletionStep.DELETE_FILE:
            if not isinstance(self.target, DeviceLocation):
                raise InvalidDeletionStepError("delete_file step requires a device location target")
        elif self.step is DeletionStep.PURGE_PLAYLISTS:
            if not isinstance(self.target, DeviceId):
                raise InvalidDeletionStepError("purge_playlists step requires a device id target")
        elif self.target is not None:
            raise InvalidDeletionStepError("mark_db_deleted step must not have a target")


@dataclass(frozen=True, slots=True)
class DeletionPlan:
    """Fixed operation identity and targets; only step progress is mutable."""

    track_id: TrackId
    steps: tuple[DeletionStepRecord, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "steps", tuple(self.steps))
        if not self.steps or self.steps[0].step is not DeletionStep.MARK_DB_DELETED:
            raise InvalidDeletionStepError("deletion plan must start with the database mark")

    @classmethod
    def for_track(cls, track: Track, *, playlist_devices: Iterable[DeviceId]) -> Self:
        """Build the default plan from the track's known locations.

        Raises `UnscannedTrackError` when the locations are unknown; a track
        present on no device still gets database and playlist cleanup steps.
        The caller must supply the complete managed-device/playlist scope,
        including devices with no audio file. Steps are deterministic.
        """
        if track.locations is None:
            raise UnscannedTrackError("cannot plan deletion for a track with unknown locations")
        locations = tuple(sorted(track.locations, key=lambda loc: (loc.device_id.value, loc.raw_path)))
        steps = [DeletionStepRecord(DeletionStep.MARK_DB_DELETED)]
        steps.extend(DeletionStepRecord(DeletionStep.DELETE_FILE, target=location) for location in locations)
        devices = sorted(
            {*playlist_devices, *(location.device_id for location in locations)}, key=lambda item: item.value
        )
        steps.extend(DeletionStepRecord(DeletionStep.PURGE_PLAYLISTS, target=device) for device in devices)
        return cls(track_id=track.track_id, steps=tuple(steps))

    @property
    def is_complete(self) -> bool:
        """True when every step is done."""
        return all(record.status is DeletionStepStatus.DONE for record in self.steps)

    @property
    def remaining(self) -> list[DeletionStepRecord]:
        """Steps that are not done yet (pending or failed) — the retry set."""
        return [record for record in self.steps if record.status is not DeletionStepStatus.DONE]
