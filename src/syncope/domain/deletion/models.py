"""Domain models for cross-cutting deletion (Omni-Delete, ADR-0011)."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Self

from syncope.domain.deletion.errors import InvalidDeletionStepError, UnscannedTrackError
from syncope.domain.devices.models import Device, DeviceId, path_key
from syncope.domain.devices.scan import FilePrecondition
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
    `PURGE_PLAYLISTS`, and `None` for the database step. `expected` is the
    immutable file observation captured before the plan was built; it is
    mandatory for `DELETE_FILE` and forbidden for the other steps. Retrying a
    step never replaces it with a fresh observation.
    """

    step: DeletionStep
    target: DeletionTarget | None = None
    expected: FilePrecondition | None = None
    status: DeletionStepStatus = DeletionStepStatus.PENDING
    error: str | None = None

    def __setattr__(self, name: str, value: object) -> None:
        if name in {"step", "target", "expected"} and hasattr(self, name):
            raise AttributeError("planned step, target and precondition cannot be reassigned")
        object.__setattr__(self, name, value)

    def __post_init__(self) -> None:
        if self.step is DeletionStep.DELETE_FILE:
            if not isinstance(self.target, DeviceLocation):
                raise InvalidDeletionStepError("delete_file step requires a device location target")
            if not isinstance(self.expected, FilePrecondition):
                raise InvalidDeletionStepError("delete_file step requires an observed file precondition")
        else:
            if self.expected is not None:
                raise InvalidDeletionStepError("only delete_file steps may carry a file precondition")
            if self.step is DeletionStep.PURGE_PLAYLISTS:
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
        if not self.steps:
            raise InvalidDeletionStepError("deletion plan must contain steps")
        marks = [record for record in self.steps if record.step is DeletionStep.MARK_DB_DELETED]
        if len(marks) != 1 or self.steps[0].step is not DeletionStep.MARK_DB_DELETED:
            raise InvalidDeletionStepError("deletion plan must start with exactly one database mark")
        file_targets: list[tuple[str, str]] = []
        devices: list[str] = []
        for record in self.steps:
            if record.step is DeletionStep.DELETE_FILE:
                assert isinstance(record.target, DeviceLocation)
                file_targets.append((record.target.device_id.value, record.target.raw_path))
            elif record.step is DeletionStep.PURGE_PLAYLISTS:
                assert isinstance(record.target, DeviceId)
                devices.append(record.target.value)
        if len(file_targets) != len(set(file_targets)):
            raise InvalidDeletionStepError("deletion plan must not repeat a file target")
        if len(devices) != len(set(devices)):
            raise InvalidDeletionStepError("deletion plan must not repeat a playlist device")

    @classmethod
    def for_track(
        cls,
        track: Track,
        *,
        playlist_devices: Iterable[DeviceId],
        preconditions: Mapping[DeviceLocation, FilePrecondition],
        devices: Sequence[Device],
    ) -> Self:
        """Build the default plan from observed locations and preconditions.

        Raises `UnscannedTrackError` when the locations are unknown. Every known
        location must have an observation captured before planning; a missing,
        conflicting or unknown-device condition is a domain error. Platform-
        equivalent Windows locations are deduplicated by `(DeviceId, path_key)`
        with a deterministic spelling, and one physical path cannot carry two
        different preconditions. A track present on no device still gets
        database and playlist cleanup steps. The caller must supply the complete
        managed-device/playlist scope, including devices with no audio file.
        """
        if track.locations is None:
            raise UnscannedTrackError("cannot plan deletion for a track with unknown locations")
        by_id = {device.device_id: device for device in devices}
        if len(by_id) != len(devices):
            raise InvalidDeletionStepError("device descriptors must have unique IDs")
        observed: dict[tuple[str, str], tuple[DeviceLocation, FilePrecondition]] = {}
        for location, precondition in preconditions.items():
            if not isinstance(precondition, FilePrecondition):
                raise InvalidDeletionStepError("preconditions must be FilePrecondition values")
            device = by_id.get(location.device_id)
            if device is None:
                raise InvalidDeletionStepError(f"precondition references an unknown device: {location.device_id.value}")
            key = (location.device_id.value, path_key(device.kind, location.raw_path))
            current = observed.get(key)
            if current is not None and current[1] != precondition:
                raise InvalidDeletionStepError(f"conflicting preconditions for one physical path: {location.raw_path}")
            if current is None or location.raw_path < current[0].raw_path:
                observed[key] = (location, precondition)

        selected: dict[tuple[str, str], tuple[DeviceLocation, FilePrecondition]] = {}
        for location in track.locations:
            device = by_id.get(location.device_id)
            if device is None:
                raise InvalidDeletionStepError(f"location belongs to an unknown device: {location.device_id.value}")
            key = (location.device_id.value, path_key(device.kind, location.raw_path))
            condition = observed.get(key)
            if condition is None:
                raise InvalidDeletionStepError(f"missing observed precondition for location: {location.raw_path}")
            current = selected.get(key)
            if current is None or location.raw_path < current[0].raw_path:
                selected[key] = (location, condition[1])

        ordered = sorted(selected.items(), key=lambda item: item[0])
        steps = [DeletionStepRecord(DeletionStep.MARK_DB_DELETED)]
        steps.extend(
            DeletionStepRecord(DeletionStep.DELETE_FILE, target=location, expected=precondition)
            for _, (location, precondition) in ordered
        )
        scope = sorted(
            {*playlist_devices, *(location.device_id for _, (location, _) in ordered)},
            key=lambda item: item.value,
        )
        steps.extend(DeletionStepRecord(DeletionStep.PURGE_PLAYLISTS, target=device) for device in scope)
        return cls(track_id=track.track_id, steps=tuple(steps))

    @property
    def is_complete(self) -> bool:
        """True when every step is done."""
        return all(record.status is DeletionStepStatus.DONE for record in self.steps)

    @property
    def remaining(self) -> list[DeletionStepRecord]:
        """Steps that are not done yet (pending or failed) — the retry set."""
        return [record for record in self.steps if record.status is not DeletionStepStatus.DONE]
