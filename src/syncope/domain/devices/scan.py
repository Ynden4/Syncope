"""Observation contracts for device scans (ADR-0008, ADR-0020).

Scanning is allowed to return usable partial data when individual subtrees are
unreadable, but completeness must remain explicit. Progress is reported as
monotonic counters because the total size of a tree is not known in advance.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Self

from syncope.domain.devices.errors import (
    InvalidFilePreconditionError,
    InvalidScanProgressError,
    InvalidScanResultError,
)
from syncope.domain.paths.models import DeviceLocation


class ScanIssueKind(StrEnum):
    """Stable category of a file that could not be observed."""

    ACCESS_DENIED = "access_denied"
    NOT_FOUND = "not_found"
    UNSAFE_OBJECT = "unsafe_object"
    UNSUPPORTED_OBJECT = "unsupported_object"
    IO_ERROR = "io_error"


@dataclass(frozen=True, slots=True)
class ScanIssue:
    """A path that could not be observed safely or completely."""

    path: str
    kind: ScanIssueKind
    message: str

    def __post_init__(self) -> None:
        if not isinstance(self.path, str) or not self.path or any(ord(char) < 32 for char in self.path):
            raise InvalidScanResultError("scan issue path must be a non-empty string without control characters")
        if not isinstance(self.kind, ScanIssueKind):
            raise InvalidScanResultError("scan issue kind must be a ScanIssueKind")
        if not isinstance(self.message, str) or not self.message.strip():
            raise InvalidScanResultError("scan issue message must be a non-empty string")


@dataclass(frozen=True, slots=True)
class ScanResult:
    """Files found by a scan plus the paths that prevented full coverage.

    A result with issues is usable for display and diagnostics but is not a
    complete observation: callers must not treat missing files as deletions.
    """

    entries: tuple[DeviceLocation, ...]
    issues: tuple[ScanIssue, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "entries", tuple(self.entries))
        object.__setattr__(self, "issues", tuple(self.issues))

    @property
    def complete(self) -> bool:
        """Whether the requested area was observed without any issues."""
        return not self.issues


class ScanPhase(StrEnum):
    """Lifecycle of one scan operation."""

    STARTED = "started"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        """Whether the phase ends the operation."""
        return self in (ScanPhase.COMPLETED, ScanPhase.FAILED, ScanPhase.CANCELLED)


@dataclass(frozen=True, slots=True)
class ScanProgress:
    """Coalesced progress of one scan.

    Counters are aggregates since start. `root` is the managed root being
    observed and `path` is the latest directory or file. Terminal phases carry
    exact final counters and a completeness flag; intermediate phases carry
    `None` because a partial traversal has no meaningful completeness yet.
    """

    phase: ScanPhase
    directories: int = 0
    files: int = 0
    issues: int = 0
    root: str | None = None
    path: str | None = None
    complete: bool | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.phase, ScanPhase):
            raise InvalidScanProgressError("progress phase must be a ScanPhase")
        if any(type(value) is not int for value in (self.directories, self.files, self.issues)):
            raise InvalidScanProgressError("scan counters must be integers")
        if min(self.directories, self.files, self.issues) < 0:
            raise InvalidScanProgressError("scan counters must not be negative")
        if self.phase.terminal and not isinstance(self.complete, bool):
            raise InvalidScanProgressError("terminal progress must carry boolean completeness")
        if not self.phase.terminal and self.complete is not None:
            raise InvalidScanProgressError("intermediate progress must not claim completeness")
        for value in (self.root, self.path):
            if value is not None and (not isinstance(value, str) or any(ord(char) < 32 for char in value)):
                raise InvalidScanProgressError("progress paths must be strings without control characters")


ScanProgressCallback = Callable[[ScanProgress], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class FilePrecondition:
    """Observed file state that a mutation must still match before acting."""

    size: int
    modified_at: datetime

    def __post_init__(self) -> None:
        if type(self.size) is not int or self.size < 0:
            raise InvalidFilePreconditionError("precondition size must be a non-negative integer")
        if not isinstance(self.modified_at, datetime) or self.modified_at.utcoffset() is None:
            raise InvalidFilePreconditionError("precondition timestamp must be timezone-aware")

    @classmethod
    def from_timestamp_ns(cls, size: int, modified_ns: int) -> Self:
        """Build a precondition from a stat result without float rounding."""
        if type(modified_ns) is not int or modified_ns < 0:
            raise InvalidFilePreconditionError("precondition timestamp must be a non-negative integer")
        seconds, nanoseconds = divmod(modified_ns, 1_000_000_000)
        modified_at = datetime.fromtimestamp(seconds, tz=UTC).replace(microsecond=nanoseconds // 1000)
        return cls(size=size, modified_at=modified_at)
