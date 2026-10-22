"""Domain models for synchronization planning (ADR-0010)."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from syncope.domain.devices.models import Device, DeviceId, device_path, path_key
from syncope.domain.paths.models import CanonicalPath, DeviceLocation
from syncope.domain.paths.normalize import to_canonical
from syncope.domain.sync.errors import InvalidSyncActionError


class SyncTopology(StrEnum):
    """Which side leads the synchronization (ADR-0010)."""

    MASTER_ANDROID = "master_android"
    MASTER_PC = "master_pc"
    BIDIRECTIONAL = "bidirectional"


class FileStructureMode(StrEnum):
    """Target file layout (ADR-0010): flat or preserving the relative tree."""

    FLAT = "flat"
    PRESERVE_TREE = "preserve_tree"


class SyncActionKind(StrEnum):
    """What a single plan entry does with a file."""

    COPY = "copy"
    DELETE = "delete"
    SKIP = "skip"


@dataclass(frozen=True, slots=True)
class SyncAction:
    """Resolved operation: layout/config changes cannot redirect its targets.

    COPY never overwrites an existing target: the executor must create it
    exclusively. DELETE must verify the planned file's size/mtime before removal.
    Adapters must recheck root containment and reject links at execution time.
    """

    kind: SyncActionKind
    path: CanonicalPath
    target: DeviceLocation
    source: DeviceLocation | None = None
    expected_size: int | None = None
    expected_modified_at: datetime | None = None

    def __post_init__(self) -> None:
        if not self.path.path.value.parts:
            raise InvalidSyncActionError("file action cannot operate on a library root")
        if self.kind is SyncActionKind.COPY:
            if self.source is None:
                raise InvalidSyncActionError("copy action requires a source device")
            if self.source.device_id == self.target.device_id:
                raise InvalidSyncActionError("copy source and target must differ")
        elif self.source is not None:
            raise InvalidSyncActionError("only copy actions may have a source")
        if self.kind is not SyncActionKind.SKIP:
            if self.expected_size is None or self.expected_modified_at is None:
                raise InvalidSyncActionError("file operations require observed size and modification time")
            if self.expected_size < 0 or self.expected_modified_at.utcoffset() is None:
                raise InvalidSyncActionError("invalid file preconditions")


@dataclass(frozen=True, slots=True)
class SyncConflict:
    """A path present on both sides in incompatible states.

    Resolution strategies live in `application/sync/resolvers` (ADR-0010);
    the resolver obtains comparison data (mtime, size, bitrate) itself.
    """

    path: CanonicalPath
    left: DeviceId
    right: DeviceId


@dataclass(slots=True)
class SyncPlan:
    """Planned synchronization outcome: ordered actions plus unresolved conflicts."""

    topology: SyncTopology
    actions: list[SyncAction] = field(default_factory=list)
    conflicts: list[SyncConflict] = field(default_factory=list)

    def validate_for_execution(self, devices: Sequence[Device]) -> None:
        """Refuse unresolved conflicts and multiple mutations of one destination.

        Device descriptors supply platform-aware path semantics and the current
        allowed scope. This is lexical validation, not symlink/race protection.
        """
        if self.conflicts:
            raise InvalidSyncActionError("unresolved conflicts prevent execution")
        by_id = {device.device_id: device for device in devices}
        if len(by_id) != len(devices):
            raise InvalidSyncActionError("device descriptors must have unique IDs")
        targets: list[tuple[DeviceId, str]] = []
        for action in self.actions:
            for location in (action.target, action.source):
                if location is None:
                    continue
                device = by_id.get(location.device_id)
                if device is None:
                    raise InvalidSyncActionError("action references an unknown device")
                canonical = to_canonical(location, device)
                if canonical is None or not canonical.path.value.parts:
                    raise InvalidSyncActionError("file operation must stay inside a managed library root")
                raw = device_path(device.kind, location.raw_path)
                if any(raw.is_relative_to(device_path(device.kind, root.raw)) for root in device.excluded):
                    raise InvalidSyncActionError("file operation targets an excluded subtree")
            if action.kind is not SyncActionKind.SKIP:
                device = by_id[action.target.device_id]
                targets.append((device.device_id, path_key(device.kind, action.target.raw_path)))
        if len(targets) != len(set(targets)):
            raise InvalidSyncActionError("multiple operations target the same location")
