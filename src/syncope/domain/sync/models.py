"""Domain models for synchronization planning (ADR-0010)."""

from dataclasses import dataclass, field
from enum import StrEnum

from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import RelativePath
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
    """A single planned file operation.

    `path` is the canonical library-relative path; the physical path on the
    target device is derived via `domain/paths` normalization using
    `FileStructureMode` (ADR-0007, ADR-0010).
    """

    kind: SyncActionKind
    path: RelativePath
    target: DeviceId
    source: DeviceId | None = None

    def __post_init__(self) -> None:
        if self.kind is SyncActionKind.COPY:
            if self.source is None:
                raise InvalidSyncActionError("copy action requires a source device")
            if self.source == self.target:
                raise InvalidSyncActionError("copy source and target must differ")
        elif self.kind is SyncActionKind.DELETE and self.source is not None:
            raise InvalidSyncActionError("delete action must not have a source device")


@dataclass(frozen=True, slots=True)
class SyncConflict:
    """A path present on both sides in incompatible states.

    Resolution strategies live in `application/sync/resolvers` (ADR-0010);
    the resolver obtains comparison data (mtime, size, bitrate) itself.
    """

    path: RelativePath
    left: DeviceId
    right: DeviceId


@dataclass(slots=True)
class SyncPlan:
    """Planned synchronization outcome: ordered actions plus unresolved conflicts."""

    topology: SyncTopology
    actions: list[SyncAction] = field(default_factory=list)
    conflicts: list[SyncConflict] = field(default_factory=list)
