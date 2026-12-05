"""Guarded deletion I/O tests."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from factories.devices import make_root, make_windows_device
from factories.paths import make_location
from syncope.application.deletion.errors import DeletionCoverageUnprovenError
from syncope.application.deletion.guards import DeletionGuards
from syncope.application.deletion.models import DeletionStepState, DeletionTarget, PlaylistGuard
from syncope.domain.devices.models import DeviceId, DeviceKind, DeviceRoot, RootRole
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.devices.scan import FilePrecondition, ScanIssue, ScanIssueKind
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.playlists.errors import PlaylistPublishRejected, PlaylistPublishUncertain
from syncope.domain.playlists.publish import PlaylistReplaceRequest
from syncope.domain.snapshots.models import DeviceSnapshot, SnapshotResult, SnapshotScopeKind, TrackSnapshot

_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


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

    def put(self, location: DeviceLocation, data: bytes, modified_at: datetime = _NOW) -> None:
        self.files[location_keys(location).path_key] = (data, modified_at)
        self.locations[location_keys(location).path_key] = location

    def _snapshot(self, locations: tuple[DeviceLocation, ...], scope_kind: SnapshotScopeKind, scope: tuple[str, ...]):
        entries = []
        for location in locations:
            found = self.files.get(location_keys(location).path_key)
            if found is not None:
                data, modified_at = found
                entries.append(TrackSnapshot(location=location, size=len(data), modified_at=modified_at))
        snapshot = DeviceSnapshot(
            device_id=self._device_id,
            taken_at=_NOW,
            entries=tuple(entries),
            kind=self._kind,
            scope=scope,
            scope_kind=scope_kind,
            complete=not self.incomplete,
        )
        return SnapshotResult(
            snapshot=snapshot,
            issues=() if not self.incomplete else (ScanIssue("x", ScanIssueKind.IO_ERROR, "incomplete"),),
        )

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
        self._transport.files[location_keys(request.location).path_key] = (request.output, _NOW)


def _windows():
    device = make_windows_device(
        roots=(
            make_root(r"C:\Music", "music", roles=frozenset({RootRole.TRACKS})),
            make_root(r"C:\Music\Playlists", "music", roles=frozenset({RootRole.PLAYLISTS})),
        )
    )
    transport = FakeDeletionDevice("pc", DeviceKind.WINDOWS, device.roots)
    return device, transport


def _guards(transport, *, publisher=None):
    device = make_windows_device(
        roots=(
            make_root(r"C:\Music", "music", roles=frozenset({RootRole.TRACKS})),
            make_root(r"C:\Music\Playlists", "music", roles=frozenset({RootRole.PLAYLISTS})),
        )
    )
    entry = SimpleNamespace(device=device)
    return DeletionGuards(
        {device.device_id: (entry, transport)},
        lambda _entry, _transport: FakeReader(transport),
        lambda _device, _transport: publisher if publisher is not None else FakePublisher(transport),
    )


async def test_inventory_selects_only_managed_m3u8() -> None:
    device, transport = _windows()
    playlist = make_location("pc", r"C:\Music\Playlists\mix.m3u8")
    transport.put(playlist, b"#EXTM3U\n")
    transport.put(make_location("pc", r"C:\Music\Artist\song.mp3"), b"audio")
    entry = SimpleNamespace(device=device)
    guards = DeletionGuards({device.device_id: (entry, transport)}, None, None)
    inventory = await guards.inventory(device.device_id)
    assert inventory.locations == (playlist,)


async def test_inventory_incomplete_and_offline_override() -> None:
    device, transport = _windows()
    transport.incomplete = True
    entry = SimpleNamespace(device=device)
    guards = DeletionGuards({device.device_id: (entry, transport)}, None, None)
    with pytest.raises(DeletionCoverageUnprovenError):
        await guards.inventory(device.device_id)
    inventory = await guards.inventory(device.device_id, allow_offline=True)
    assert inventory.locations == ()
    assert inventory.warnings == frozenset({"playlist_scope_incomplete"})


async def test_incomplete_observe_is_not_absence() -> None:
    device, transport = _windows()
    entry = SimpleNamespace(device=device)
    guards = DeletionGuards({device.device_id: (entry, transport)}, None, None)
    transport.incomplete = True
    with pytest.raises(DeletionCoverageUnprovenError):
        await guards.observe(device.device_id, (make_location("pc", r"C:\Music\Artist\song.mp3"),))


async def test_unlink_requires_exact_facts_and_postchecks() -> None:
    _device, transport = _windows()
    location = make_location("pc", r"C:\Music\Artist\song.mp3")
    transport.put(location, b"audio")
    guards = _guards(transport)
    target = DeletionTarget(location, FilePrecondition(size=5, modified_at=_NOW))
    outcome = await guards.unlink(target)
    assert outcome.state is DeletionStepState.DONE
    assert outcome.observation == "absent"
    assert transport.remove_calls == 1

    transport.put(location, b"audio")
    changed = DeletionTarget(location, FilePrecondition(size=5, modified_at=datetime(2020, 1, 1, tzinfo=UTC)))
    outcome = await guards.unlink(changed)
    assert outcome.state is DeletionStepState.FAILED
    assert transport.remove_calls == 1


async def test_unlink_digest_mismatch_and_missing_file() -> None:
    _device, transport = _windows()
    location = make_location("pc", r"C:\Music\Artist\song.mp3")
    transport.put(location, b"audio")
    guards = _guards(transport)
    target = DeletionTarget(location, FilePrecondition(size=5, modified_at=_NOW), "0" * 64)
    outcome = await guards.unlink(target)
    assert outcome.state is DeletionStepState.FAILED
    assert transport.remove_calls == 0

    transport.files.clear()
    present = DeletionTarget(location, FilePrecondition(size=5, modified_at=_NOW))
    assert (await guards.unlink(present)).state is DeletionStepState.FAILED


async def test_verify_absence_noop_and_appearance_is_stale() -> None:
    _device, transport = _windows()
    location = make_location("pc", r"C:\Music\Artist\song.mp3")
    guards = _guards(transport)
    target = DeletionTarget(location, None)
    assert (await guards.unlink(target)).state is DeletionStepState.DONE
    assert transport.remove_calls == 0
    transport.put(location, b"audio")
    outcome = await guards.unlink(target)
    assert outcome.state is DeletionStepState.FAILED
    assert transport.remove_calls == 0


async def test_unlink_pre_dispatch_and_uncertain_errors() -> None:
    _device, transport = _windows()
    location = make_location("pc", r"C:\Music\Artist\song.mp3")
    transport.put(location, b"audio")
    guards = _guards(transport)
    target = DeletionTarget(location, FilePrecondition(size=5, modified_at=_NOW))
    transport.remove_error = ValueError("precondition mismatch")
    assert (await guards.unlink(target)).state is DeletionStepState.FAILED
    transport.remove_error = RuntimeError("connection reset")
    assert (await guards.unlink(target)).state is DeletionStepState.UNCERTAIN


async def test_rewrite_success_unsupported_and_uncertain() -> None:
    _device, transport = _windows()
    location = make_location("pc", r"C:\Music\Playlists\mix.m3u8")
    data = b"#EXTM3U\nC:\\Music\\Artist\\song.mp3\n"
    transport.put(location, data)
    original = DeletionTarget(
        location, FilePrecondition(size=len(data), modified_at=_NOW), hashlib.sha256(data).hexdigest()
    )
    output = b"#EXTM3U\n"
    guard = PlaylistGuard(original=original, output=output, removed_lines=(2,))

    publisher = FakePublisher(transport)
    guards = _guards(transport, publisher=publisher)
    outcome = await guards.rewrite(guard)
    assert outcome.state is DeletionStepState.DONE
    assert outcome.observation == "output"
    assert publisher.requests

    transport.put(location, data)
    guards = _guards(transport, publisher=FakePublisher(transport, supported=False))
    assert (await guards.rewrite(guard)).state is DeletionStepState.FAILED

    transport.put(location, data)
    guards = _guards(transport, publisher=FakePublisher(transport, mode="uncertain"))
    assert (await guards.rewrite(guard)).state is DeletionStepState.UNCERTAIN


async def test_rewrite_rejects_changed_original() -> None:
    _device, transport = _windows()
    location = make_location("pc", r"C:\Music\Playlists\mix.m3u8")
    data = b"#EXTM3U\nold\n"
    transport.put(location, data, datetime(2020, 1, 1, tzinfo=UTC))
    original = DeletionTarget(
        location, FilePrecondition(size=len(data), modified_at=_NOW), hashlib.sha256(data).hexdigest()
    )
    guard = PlaylistGuard(original=original, output=b"#EXTM3U\n", removed_lines=(2,))
    guards = _guards(transport)
    outcome = await guards.rewrite(guard)
    assert outcome.state is DeletionStepState.FAILED
    assert outcome.observation == "original"
