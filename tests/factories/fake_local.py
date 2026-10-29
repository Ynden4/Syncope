"""In-memory local backend for cross-platform Android transfer tests."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from syncope.domain.devices.scan import FilePrecondition
from syncope.infra.fs.errors import (
    DeviceAlreadyExistsError,
    DeviceIOError,
    DevicePreconditionError,
)


def _mtime(path: Path) -> datetime:
    stat = path.stat()
    seconds, nanoseconds = divmod(stat.st_mtime_ns, 1_000_000_000)
    return datetime.fromtimestamp(seconds, tz=UTC).replace(microsecond=nanoseconds // 1000)


@dataclass
class FakeLocalSource:
    """Memory-backed source that can simulate a mid-transfer change."""

    path: Path
    data: bytes
    modified_at: datetime
    changed: bool = False
    closed: bool = False
    position: int = 0

    async def read(self, size: int) -> bytes:
        chunk = self.data[self.position : self.position + size]
        self.position += len(chunk)
        return chunk

    async def verify_unchanged(self, expected: FilePrecondition) -> None:
        if self.changed or len(self.data) != expected.size or self.modified_at != expected.modified_at:
            raise DevicePreconditionError(f"source changed during copy: {self.path}")

    async def close(self) -> None:
        self.closed = True


@dataclass
class FakeLocalTemp:
    """Temporary destination with a no-replace publication check."""

    target: Path
    data: bytearray = field(default_factory=bytearray)
    _modified_at: datetime | None = None
    published: bool = False
    closed: bool = False
    fail_write: bool = False
    fail_mtime: bool = False
    path: Path = field(init=False)

    def __post_init__(self) -> None:
        self.target.parent.mkdir(parents=True, exist_ok=True)
        handle, name = tempfile.mkstemp(prefix=".syncope-test-", dir=self.target.parent)
        os.close(handle)
        self.path = Path(name)

    async def write(self, data: bytes) -> None:
        if self.fail_write:
            raise DeviceIOError("disk full")
        self.data.extend(data)

    async def verify_size(self, expected: int) -> None:
        if len(self.data) != expected:
            raise DeviceIOError("size mismatch")

    async def set_modified_at(self, modified_at: datetime) -> None:
        if self.fail_mtime:
            return
        self._modified_at = modified_at

    async def modified_at(self) -> datetime:
        return self._modified_at or datetime(1970, 1, 1, tzinfo=UTC)

    async def flush(self) -> None:
        return None

    async def publish(self) -> None:
        if self.target.exists():
            raise DeviceAlreadyExistsError(str(self.target))
        self.path.write_bytes(bytes(self.data))
        if self._modified_at is not None:
            epoch = self._modified_at.timestamp()
            os.utime(self.path, (epoch, epoch))
        os.replace(self.path, self.target)
        self.published = True

    async def close(self) -> None:
        self.closed = True
        if not self.published:
            self.path.unlink(missing_ok=True)


class FakeLocalBackend:
    """Cross-platform local backend injected into ``AndroidDevice`` tests."""

    def __init__(self) -> None:
        self.sources: list[FakeLocalSource] = []
        self.destinations: list[FakeLocalTemp] = []
        self.fail_write = False
        self.fail_mtime = False
        self.changed_source = False

    def open_source(self, path: Path, expected: FilePrecondition) -> FakeLocalSource:
        data = path.read_bytes()
        if len(data) != expected.size or _mtime(path) != expected.modified_at:
            raise DevicePreconditionError(str(path))
        source = FakeLocalSource(path=path, data=data, modified_at=_mtime(path), changed=self.changed_source)
        self.sources.append(source)
        return source

    def prepare_destination(self, path: Path) -> FakeLocalTemp:
        if path.exists():
            raise DeviceAlreadyExistsError(str(path))
        destination = FakeLocalTemp(target=path, fail_write=self.fail_write, fail_mtime=self.fail_mtime)
        self.destinations.append(destination)
        return destination
