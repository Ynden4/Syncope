"""Persistent in-memory playlist world for CLI end-to-end tests."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from syncope.application.playlists.sync.models import PlaylistReplaceRequest
from syncope.domain.devices.models import DeviceId, DeviceKind, device_path
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.errors import PlaylistPublishRejected
from syncope.domain.snapshots.models import (
    DeviceSnapshot,
    SnapshotResult,
    SnapshotScopeKind,
    TrackSnapshot,
)


@dataclass
class FileState:
    data: bytes
    mtime: int


@dataclass
class DeviceState:
    kind: DeviceKind
    supported: bool = True
    roots: tuple[str, ...] = ()
    files: dict[str, FileState] = field(default_factory=dict)

    def write(self, raw: str, data: bytes, mtime: int, state: PlaylistState) -> None:
        self.files[raw] = FileState(data, mtime)
        state.save()


@dataclass
class PlaylistState:
    path: Path
    devices: dict[str, DeviceState]

    @classmethod
    def create(
        cls,
        path: Path,
        devices: dict[str, tuple[DeviceKind, bool]],
        roots: dict[str, tuple[str, ...]] | None = None,
    ) -> PlaylistState:
        root_map = roots or {}
        state = cls(
            path,
            {
                device: DeviceState(kind, supported, root_map.get(device, ()))
                for device, (kind, supported) in devices.items()
            },
        )
        state.save()
        return state

    @classmethod
    def load(cls, path: Path) -> PlaylistState:
        payload = json.loads(path.read_text(encoding="utf-8"))
        devices: dict[str, DeviceState] = {}
        for device_id, raw in payload["devices"].items():
            devices[device_id] = DeviceState(
                kind=DeviceKind(raw["kind"]),
                supported=bool(raw["supported"]),
                roots=tuple(raw.get("roots", ())),
                files={
                    path: FileState(base64.b64decode(value["data"]), int(value["mtime"]))
                    for path, value in raw["files"].items()
                },
            )
        return cls(path, devices)

    def save(self) -> None:
        payload = {
            "devices": {
                device_id: {
                    "kind": device.kind.value,
                    "supported": device.supported,
                    "roots": list(device.roots),
                    "files": {
                        path: {"data": base64.b64encode(item.data).decode("ascii"), "mtime": item.mtime}
                        for path, item in sorted(device.files.items())
                    },
                }
                for device_id, device in sorted(self.devices.items())
            }
        }
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        os.replace(temporary, self.path)

    def write(
        self,
        device_id: str,
        raw: str,
        data: bytes,
        mtime: int,
    ) -> None:
        self.devices[device_id].write(raw, data, mtime, self)

    def file(self, device_id: str, raw: str) -> FileState | None:
        return self.devices[device_id].files.get(raw)


class StateTransport:
    """Evidence/content transport backed by the persisted state file."""

    def __init__(self, state: PlaylistState, device_id: str) -> None:
        self._state = state
        self.device_id = DeviceId(device_id)
        self._device = state.devices[device_id]

    async def take_snapshot_for(self, locations) -> SnapshotResult:
        requested: list[DeviceLocation] = []
        seen: set[str] = set()
        for location in locations:
            if location.raw_path in seen:
                continue
            seen.add(location.raw_path)
            requested.append(location)
        entries = tuple(
            TrackSnapshot(
                location=location,
                size=len(item.data),
                modified_at=datetime.fromtimestamp(item.mtime, UTC),
            )
            for location in requested
            for item in (self._device.files.get(location.raw_path),)
            if item is not None
        )
        return SnapshotResult(
            snapshot=DeviceSnapshot(
                device_id=self.device_id,
                taken_at=datetime.now(UTC),
                entries=entries,
                kind=self._device.kind,
                scope=tuple(location.raw_path for location in requested),
                scope_kind=SnapshotScopeKind.LOCATIONS,
                complete=True,
            )
        )

    async def take_snapshot(self, roots) -> SnapshotResult:
        raw_roots = tuple(root.raw for root in roots) if roots else self._device.roots
        if not raw_roots:
            raise PlaylistPublishRejected("fake state has no scan roots")
        parsed_roots = tuple(device_path(self._device.kind, raw) for raw in raw_roots)
        entries: list[TrackSnapshot] = []
        for raw, item in sorted(self._device.files.items()):
            parsed = device_path(self._device.kind, raw)
            if any(parsed.is_relative_to(root) for root in parsed_roots):
                entries.append(
                    TrackSnapshot(
                        location=DeviceLocation(self.device_id, raw),
                        size=len(item.data),
                        modified_at=datetime.fromtimestamp(item.mtime, UTC),
                    )
                )
        return SnapshotResult(
            snapshot=DeviceSnapshot(
                device_id=self.device_id,
                taken_at=datetime.now(UTC),
                entries=tuple(entries),
                kind=self._device.kind,
                scope=raw_roots,
                scope_kind=SnapshotScopeKind.LIBRARY,
                complete=True,
            )
        )

    async def read_slice(self, location: DeviceLocation, offset: int, size: int) -> bytes:
        item = self._device.files.get(location.raw_path)
        if item is None:
            raise PlaylistPublishRejected("file is missing")
        return item.data[offset : offset + size]


class StateReader:
    """Playlist reader with the same precondition checks as production readers."""

    def __init__(self, state: PlaylistState, device_id: str) -> None:
        self._state = state
        self._device_id = device_id

    async def read(
        self,
        location: DeviceLocation,
        expected: FilePrecondition,
        *,
        max_bytes: int,
    ) -> bytes:
        item = self._state.file(self._device_id, location.raw_path)
        if item is None:
            raise PlaylistPublishRejected("playlist is missing")
        if expected.size != len(item.data) or int(expected.modified_at.timestamp()) != item.mtime:
            raise PlaylistPublishRejected("playlist changed")
        if len(item.data) > max_bytes:
            raise PlaylistPublishRejected("playlist exceeds the read limit")
        return item.data

    async def aclose(self) -> None:
        return None


class StatePublisher:
    """Publisher enforcing the same original facts and reporting honest support."""

    def __init__(self, state: PlaylistState, device_id: str) -> None:
        self._state = state
        self._device_id = device_id

    async def supports(self, location: DeviceLocation) -> bool:
        device = self._state.devices[self._device_id]
        if device.kind not in (DeviceKind.WINDOWS, DeviceKind.ANDROID):
            return False
        if not location.raw_path.lower().endswith(".m3u8"):
            return False
        return device.supported and location.raw_path in device.files

    async def read(
        self,
        location: DeviceLocation,
        expected: FilePrecondition,
        *,
        max_bytes: int,
    ) -> bytes:
        return await StateReader(self._state, self._device_id).read(
            location,
            expected,
            max_bytes=max_bytes,
        )

    async def replace(self, request: PlaylistReplaceRequest) -> None:
        item = self._state.file(self._device_id, request.location.raw_path)
        if item is None:
            raise PlaylistPublishRejected("playlist is missing")
        if len(item.data) != request.expected.size or item.mtime != int(request.expected.modified_at.timestamp()):
            raise PlaylistPublishRejected("playlist no longer matches its precondition")
        if hashlib.sha256(item.data).hexdigest() != request.original_sha256:
            raise PlaylistPublishRejected("playlist bytes changed")
        self._state.write(
            self._device_id,
            request.location.raw_path,
            request.output,
            item.mtime + 1,
        )

    async def supports_create(self, location: DeviceLocation) -> bool:
        device = self._state.devices[self._device_id]
        return (
            device.kind in (DeviceKind.WINDOWS, DeviceKind.ANDROID)
            and device.supported
            and location.raw_path.lower().endswith(".m3u8")
        )

    async def create(self, target: DeviceLocation, content: bytes) -> None:
        if self._state.file(self._device_id, target.raw_path) is not None:
            raise PlaylistPublishRejected("playlist target already exists")
        self._state.write(self._device_id, target.raw_path, content, 1_700_000_000)


def make_payload(state: PlaylistState) -> dict[str, Any]:
    """Small diagnostic payload used by tests that inspect the fake world."""
    return {
        device_id: {
            path: {"sha256": hashlib.sha256(item.data).hexdigest(), "mtime": item.mtime}
            for path, item in device.files.items()
        }
        for device_id, device in state.devices.items()
    }
