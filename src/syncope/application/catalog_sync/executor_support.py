"""Support values and helpers for fail-stop catalog synchronization."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime

from syncope.application.catalog_sync.errors import SyncExecutionError
from syncope.application.catalog_sync.ports import SyncRecoveryObservation, SyncStepState
from syncope.application.dto.tasks import TaskError
from syncope.domain.devices.models import Device, DeviceKind, device_path, path_key
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.snapshots.models import SnapshotScopeKind, TrackSnapshot
from syncope.domain.sync.models import SyncAction, SyncFileDelete

_HASH_CHUNK = 1024 * 1024


class _PublishState:
    """Tracks whether the target publication request was dispatched."""

    published: bool = False

    def mark(self) -> None:
        self.published = True


@dataclass(slots=True)
class SyncStep:
    """Runtime state of one planned action."""

    action: SyncAction
    state: SyncStepState = SyncStepState.PENDING
    code: str | None = None


@dataclass(slots=True)
class SyncDeleteStep:
    """Runtime state of one promoted DELETE action."""

    delete: SyncFileDelete
    state: SyncStepState = SyncStepState.PENDING
    code: str | None = None
    observation: SyncRecoveryObservation | None = None


@dataclass(frozen=True, slots=True)
class SyncExecutionResult:
    """Final counts of one apply; steps after the first failure stay pending."""

    plan_id: str
    steps: tuple[SyncStep, ...]
    delete_steps: tuple[SyncDeleteStep, ...] = ()
    completed: int = 0
    failed: int = 0
    uncertain: int = 0
    pending: int = 0
    requires_new_plan: bool = False
    blocked: bool = False
    delete_previews: tuple[str, ...] = ()
    error: TaskError | None = None
    diagnostics: tuple[str, ...] = field(default_factory=tuple)

    @property
    def complete(self) -> bool:
        return (
            self.error is None and self.failed == 0 and self.uncertain == 0 and self.pending == 0 and not self.blocked
        )


def _timestamp_matches(actual: datetime, expected: datetime, device: Device) -> bool:
    if device.kind is DeviceKind.WINDOWS:
        return actual.astimezone(UTC) == expected.astimezone(UTC)
    return int(actual.timestamp()) == int(expected.timestamp())


def _counts(
    steps: list[SyncStep],
    delete_steps: list[SyncDeleteStep] | None = None,
) -> dict[str, int]:
    all_states = [step.state for step in steps]
    if delete_steps:
        all_states.extend(step.state for step in delete_steps)
    return {
        "done": sum(state is SyncStepState.DONE for state in all_states),
        "failed": sum(state is SyncStepState.FAILED for state in all_states),
        "uncertain": sum(state is SyncStepState.UNCERTAIN for state in all_states),
        "pending": sum(state is SyncStepState.PENDING for state in all_states),
    }


def _failure_code(exc: Exception) -> str:
    name = type(exc).__name__.casefold()
    if "alreadyexists" in name:
        return "sync_target_exists"
    if "precondition" in name or "notfound" in name:
        return "sync_source_changed"
    if "unsafe" in name or "symlink" in name:
        return "sync_unsafe_path"
    if "unsupported" in name:
        return "sync_unsupported"
    return "sync_copy_failed"


async def _observe_exact(
    transport: BaseDevice,
    device: Device,
    location: DeviceLocation,
) -> TrackSnapshot | None:
    result = await transport.take_snapshot_for((location,))
    snapshot = result.snapshot
    if (
        snapshot.device_id != device.device_id
        or snapshot.kind is not device.kind
        or snapshot.scope_kind is not SnapshotScopeKind.LOCATIONS
        or snapshot.excluded
        or not snapshot.complete
        or result.issues
    ):
        raise SyncExecutionError("targeted observation did not prove exact coverage")
    raw_location = device_path(device.kind, location.raw_path)
    if any(raw_location.is_relative_to(device_path(device.kind, root.raw)) for root in device.excluded):
        raise SyncExecutionError("targeted observation requested an excluded location")
    requested = {path_key(device.kind, location.raw_path)}
    if {path_key(device.kind, raw) for raw in snapshot.scope} != requested:
        raise SyncExecutionError("targeted observation covered a different location set")
    if len(snapshot.entries) > 1:
        raise SyncExecutionError("targeted observation returned duplicate entries")
    if snapshot.entries and path_key(device.kind, snapshot.entries[0].location.raw_path) != next(iter(requested)):
        raise SyncExecutionError("targeted observation returned a different location")
    return snapshot.entries[0] if snapshot.entries else None


async def _hash_source(transport: BaseDevice, location: DeviceLocation, size: int) -> str:
    digest = hashlib.sha256()
    offset = 0
    while offset < size:
        wanted = min(_HASH_CHUNK, size - offset)
        chunk = await transport.read_slice(location, offset, wanted)
        if len(chunk) != wanted:
            raise SyncExecutionError("short source read while hashing")
        digest.update(chunk)
        offset += len(chunk)
    return digest.hexdigest()
