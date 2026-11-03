"""Domain models for synchronization planning (ADR-0010)."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from syncope.domain.devices.models import Device, DeviceId, DeviceKind, device_path, path_key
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
    Preconditions describe the observation taken before execution; a COPY may
    not read a path that another action of the same plan creates. Adapters must
    recheck root containment and reject links at execution time.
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
        """Refuse unresolved conflicts, duplicate destinations and unsafe lifetimes.

        Device descriptors supply platform-aware path semantics and the current
        allowed scope. For DELETE, `action.path` must match the target; for COPY,
        it must match the source, while the target may use a different relative
        path in FLAT layout but never another slot. A DELETE of a path that a
        later COPY reads is refused. COPY followed by DELETE is allowed only
        under sequential fail-stop execution: the executor must not run the
        DELETE after a failed or uncertain source COPY. A COPY may not read a
        path created by another action of this plan, because preconditions refer
        to the observation taken before execution; such a pipeline requires a
        separate replan. This is lexical validation, not symlink/race protection.
        """
        if self.conflicts:
            raise InvalidSyncActionError("unresolved conflicts prevent execution")
        by_id = {device.device_id: device for device in devices}
        if len(by_id) != len(devices):
            raise InvalidSyncActionError("device descriptors must have unique IDs")

        def device_for(location: DeviceLocation) -> Device:
            device = by_id.get(location.device_id)
            if device is None:
                raise InvalidSyncActionError("action references an unknown device")
            canonical = to_canonical(location, device)
            if canonical is None or not canonical.path.value.parts:
                raise InvalidSyncActionError("file operation must stay inside a managed library root")
            raw = device_path(device.kind, location.raw_path)
            if any(raw.is_relative_to(device_path(device.kind, root.raw)) for root in device.excluded):
                raise InvalidSyncActionError("file operation targets an excluded subtree")
            return device

        def matches(location: DeviceLocation, device: Device, canonical: CanonicalPath) -> bool:
            observed = to_canonical(location, device)
            if observed is None or observed.slot != canonical.slot:
                return False
            if device.kind is DeviceKind.WINDOWS:
                return str(observed.path.value).lower() == str(canonical.path.value).lower()
            return observed.path == canonical.path

        def key(device: Device, location: DeviceLocation) -> tuple[str, str]:
            return (device.device_id.value, path_key(device.kind, location.raw_path))

        targets: list[tuple[str, str]] = []
        copy_targets: set[tuple[str, str]] = set()
        copies: list[tuple[int, Device, DeviceLocation]] = []
        delete_positions: dict[tuple[str, str], int] = {}
        for index, action in enumerate(self.actions):
            target_device = device_for(action.target)
            source_device: Device | None = None
            if action.source is not None:
                source_device = device_for(action.source)
            if action.kind is SyncActionKind.COPY:
                assert action.source is not None and source_device is not None
                if not matches(action.source, source_device, action.path):
                    raise InvalidSyncActionError("copy action path must match its source location")
                target_canonical = to_canonical(action.target, target_device)
                assert target_canonical is not None
                if target_canonical.slot != action.path.slot:
                    raise InvalidSyncActionError("copy target must stay in the action's library slot")
                copies.append((index, source_device, action.source))
                target_key = key(target_device, action.target)
                copy_targets.add(target_key)
                targets.append(target_key)
            elif action.kind is SyncActionKind.DELETE:
                if not matches(action.target, target_device, action.path):
                    raise InvalidSyncActionError("delete action path must match its target location")
                delete_positions[key(target_device, action.target)] = index
                targets.append(key(target_device, action.target))
        if len(targets) != len(set(targets)):
            raise InvalidSyncActionError("multiple operations target the same location")

        for index, source_device, source in copies:
            source_key = key(source_device, source)
            if source_key in copy_targets:
                raise InvalidSyncActionError("copy source is created by another action in the same plan")
            delete_index = delete_positions.get(source_key)
            if delete_index is not None and delete_index < index:
                raise InvalidSyncActionError("copy source is deleted earlier in the same plan")
