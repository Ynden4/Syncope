"""In-memory deletion transports and playlist collaborators."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from syncope.domain.devices.models import DeviceId, DeviceKind, DeviceRoot
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.devices.scan import ScanIssue, ScanIssueKind
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.playlists.errors import PlaylistPublishRejected, PlaylistPublishUncertain
from syncope.domain.playlists.publish import PlaylistReplaceRequest
from syncope.domain.snapshots.models import DeviceSnapshot, SnapshotResult, SnapshotScopeKind, TrackSnapshot

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


class FakeDeletionDevice(BaseDevice):
    def __init__(self, device_id: str, kind: DeviceKind, roots: tuple[DeviceRoot, ...]) -> None:
        self._device_id = DeviceId(device_id)
        self._kind = kind
        self._roots = roots
        self.files: dict[str, tuple[bytes, datetime]] = {}
        self.locations: dict[str, DeviceLocation] = {}
        self.incomplete = False
        self.remove_error: Exception | None = None
        self.removed: list[DeviceLocation] = []
        self.remove_calls = 0

    @property
    def device_id(self) -> DeviceId:
        return self._device_id

    def put(self, location: DeviceLocation, data: bytes, modified_at: datetime = NOW) -> None:
        key = location_keys(location).path_key
        self.files[key] = (data, modified_at)
        self.locations[key] = location

    def _snapshot(self, locations, scope_kind, scope):
        entries = []
        for location in locations:
            found = self.files.get(location_keys(location).path_key)
            if found is not None:
                data, modified_at = found
                entries.append(TrackSnapshot(location=location, size=len(data), modified_at=modified_at))
        snapshot = DeviceSnapshot(
            device_id=self._device_id,
            taken_at=NOW,
            entries=tuple(entries),
            kind=self._kind,
            scope=scope,
            scope_kind=scope_kind,
            complete=not self.incomplete,
        )
        issues = () if not self.incomplete else (ScanIssue("x", ScanIssueKind.IO_ERROR, "incomplete"),)
        return SnapshotResult(snapshot=snapshot, issues=issues)

    async def take_snapshot_for(self, locations, *, on_progress=None):
        ordered = tuple(locations)
        return self._snapshot(ordered, SnapshotScopeKind.LOCATIONS, tuple(item.raw_path for item in ordered))

    async def take_snapshot(self, path=None, *, on_progress=None):
        return self._snapshot(
            tuple(self.locations.values()), SnapshotScopeKind.LIBRARY, tuple(root.raw for root in self._roots)
        )

    async def take_flat_proof(self, roots):
        raw_roots = tuple(root.raw for root in roots)
        selected = tuple(
            location
            for location in self.locations.values()
            if any(location.raw_path.startswith(root + "/") for root in raw_roots)
        )
        return self._snapshot(selected, SnapshotScopeKind.LIBRARY, raw_roots)

    async def remove(self, location, *, expected):
        self.remove_calls += 1
        if self.remove_error is not None:
            raise self.remove_error
        found = self.files.get(location_keys(location).path_key)
        if found is None:
            raise FileNotFoundError(location.raw_path)
        data, modified_at = found
        if len(data) != expected.size or modified_at.astimezone(UTC) != expected.modified_at.astimezone(UTC):
            raise ValueError("precondition mismatch")
        self.files.pop(location_keys(location).path_key)
        self.removed.append(location)

    async def read_slice(self, location, offset, size):
        found = self.files.get(location_keys(location).path_key)
        if found is None:
            raise FileNotFoundError(location.raw_path)
        return found[0][offset : offset + size]

    async def scan(self, path, *, on_progress=None):
        raise NotImplementedError

    async def full_scan(self, *, on_progress=None):
        raise NotImplementedError

    async def exists(self, location):
        return location_keys(location).path_key in self.files

    async def push(self, local, location, *, expected):
        raise NotImplementedError

    async def pull(self, location, local, *, expected):
        raise NotImplementedError


class FakeReader:
    def __init__(self, transport: FakeDeletionDevice) -> None:
        self._transport = transport
        self.closed = False

    async def read(self, location, expected, *, max_bytes):
        found = self._transport.files.get(location_keys(location).path_key)
        if found is None:
            raise FileNotFoundError(location.raw_path)
        data, modified_at = found
        if len(data) != expected.size or modified_at.astimezone(UTC) != expected.modified_at.astimezone(UTC):
            raise ValueError("precondition mismatch")
        return data[:max_bytes]

    async def aclose(self):
        self.closed = True


class FakePublisher:
    def __init__(self, transport: FakeDeletionDevice, *, supported=True, mode="ok") -> None:
        self._transport = transport
        self.supported = supported
        self.mode = mode
        self.requests: list[PlaylistReplaceRequest] = []

    async def supports(self, location):
        return self.supported

    async def replace(self, request):
        if self.mode == "uncertain":
            raise PlaylistPublishUncertain("unknown")
        if self.mode == "rejected":
            raise PlaylistPublishRejected("rejected")
        found = self._transport.files.get(location_keys(request.location).path_key)
        if found is None or hashlib.sha256(found[0]).hexdigest() != request.original_sha256:
            raise PlaylistPublishRejected("stale")
        self.requests.append(request)
        self._transport.files[location_keys(request.location).path_key] = (request.output, NOW)


class FakePlanner:
    def __init__(self, *, device=True, deletion=True, matching=True) -> None:
        self.device_ok = device
        self.deletion_ok = deletion
        self.matching_ok = matching
        self.artifact = None

    @property
    def policy_matching_min_score(self):
        return None

    def device_fingerprint_for(self, artifact):
        return artifact.device_fingerprint if self.device_ok else "0" * 64

    def deletion_fingerprint_for(self, *args, **kwargs):
        assert self.artifact is not None
        return self.artifact.deletion_fingerprint if self.deletion_ok else "0" * 64

    async def matching_fingerprint_for(self, artifact, matched_copies, matching_min_score):
        return artifact.matching_fingerprint if self.matching_ok else "0" * 64


__all__ = ["NOW", "FakeDeletionDevice", "FakePlanner", "FakePublisher", "FakeReader"]
