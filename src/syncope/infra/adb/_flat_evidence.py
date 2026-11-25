"""Bounded, read-only flat-directory proof for Android (ADR-0030).

The regular sync ``LIST`` response ends with ``DONE`` even when ``opendir`` or a
``readdir`` call failed, so it is never used as absence evidence. This module
walks one directory per ``find -mindepth 1 -maxdepth 1 -print0`` request under a
strict byte/time budget, observes every child with numeric ``stat_v2`` and
re-checks the directory identity before and after the listing.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath

from syncope.domain.devices.errors import InvalidDeviceRootsError
from syncope.domain.devices.models import Device, DeviceKind, DeviceRoot
from syncope.domain.devices.scan import ScanIssue, ScanIssueKind
from syncope.domain.paths.errors import InvalidPathError
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.snapshots.models import (
    DeviceSnapshot,
    SnapshotResult,
    SnapshotScopeKind,
    TrackSnapshot,
)
from syncope.infra._namespace import contains_reserved_component
from syncope.infra.adb import _paths
from syncope.infra.adb._client import AdbGateway, RemoteStat
from syncope.infra.adb._paths import AndroidPathMap
from syncope.infra.adb._shell import quote, symlink_mode
from syncope.infra.adb.errors import AdbDeviceError


@dataclass(frozen=True, slots=True)
class FlatProofLimits:
    """Hard bounds of one flat proof invocation."""

    wall_seconds: float = 30.0
    shell_seconds: float = 5.0
    max_bytes: int = 4 * 1024 * 1024
    max_children: int = 50_000
    max_directories: int = 5_000


DEFAULT_FLAT_LIMITS = FlatProofLimits()


@dataclass(slots=True)
class _ProofState:
    entries: list[TrackSnapshot]
    issues: list[ScanIssue]
    directories: int = 0
    children: int = 0
    seen: set[tuple[int | None, int | None]] | None = None


def _issue(path: str, kind: ScanIssueKind, message: str) -> ScanIssue:
    safe = "".join(char if ord(char) >= 32 else "?" for char in path)
    return ScanIssue(path=safe or "/", kind=kind, message=message)


def _same_directory(before: RemoteStat, after: RemoteStat | None) -> bool:
    return (
        after is not None
        and after.is_directory
        and (before.dev, before.ino, before.mtime) == (after.dev, after.ino, after.mtime)
    )


def _parse_find(output: bytes, directory: PurePosixPath) -> tuple[tuple[PurePosixPath, ...], str | None]:
    if output == b"":
        return (), None
    if not output.endswith(b"\x00"):
        return (), "find output is not a complete NUL list"
    parts = output[:-1].split(b"\x00")
    paths: list[PurePosixPath] = []
    seen: set[str] = set()
    for raw in parts:
        if not raw:
            return (), "find output contains an empty entry"
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return (), "find output contains an invalid UTF-8 name"
        child = PurePosixPath(text)
        if not child.is_absolute() or child.parent != directory:
            return (), "find returned a path outside the requested directory"
        if child.name in (".", "..") or "/" in child.name:
            return (), "find returned an invalid child name"
        key = str(child)
        if key in seen:
            return (), "find returned a duplicate child"
        seen.add(key)
        paths.append(child)
    return tuple(sorted(paths, key=lambda item: str(item), reverse=True)), None


async def take_flat_proof(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    roots: tuple[DeviceRoot, ...],
    *,
    limits: FlatProofLimits = DEFAULT_FLAT_LIMITS,
) -> SnapshotResult:
    """Walk every selected root once and return explicit coverage."""
    state = _ProofState(entries=[], issues=[])
    configured_roots = tuple(PurePosixPath(root.raw) for root in roots)
    try:
        async with asyncio.timeout(limits.wall_seconds):
            mapping = await path_map.ensure(gateway, require_all=False)
            physical_roots: list[tuple[DeviceRoot, PurePosixPath]] = []
            for root in roots:
                physical = mapping.get(root.raw)
                if physical is None:
                    state.issues.append(_issue(root.raw, ScanIssueKind.NOT_FOUND, "configured root is unavailable"))
                    continue
                physical_roots.append((root, physical))
            for root, physical_root in physical_roots:
                await _walk_root(gateway, device, path_map, mapping, root, physical_root, state, limits)
            after = await path_map.ensure(gateway, require_all=False)
            for root in roots:
                if mapping.get(root.raw) != after.get(root.raw):
                    state.issues.append(
                        _issue(root.raw, ScanIssueKind.UNSAFE_OBJECT, "root mapping changed during the flat proof")
                    )
    except TimeoutError:
        state.issues.append(_issue("/", ScanIssueKind.IO_ERROR, "flat proof exceeded its wall-clock budget"))
    except AdbDeviceError as exc:
        state.issues.append(_issue("/", ScanIssueKind.IO_ERROR, f"flat proof unavailable: {exc}"))
    except Exception as exc:
        state.issues.append(_issue("/", ScanIssueKind.IO_ERROR, f"flat proof failed: {type(exc).__name__}: {exc}"))
    state.entries.sort(key=lambda entry: _paths.path_sort_key(PurePosixPath(entry.location.raw_path)))
    snapshot = DeviceSnapshot(
        device_id=device.device_id,
        taken_at=datetime.now(UTC),
        entries=tuple(state.entries),
        kind=DeviceKind.ANDROID,
        scope=tuple(str(path) for path in configured_roots),
        scope_kind=SnapshotScopeKind.LIBRARY,
        excluded=tuple(root.raw for root in device.excluded),
        complete=not state.issues,
    )
    return SnapshotResult(snapshot=snapshot, issues=tuple(state.issues))


async def _walk_root(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    mapping: dict[str, PurePosixPath | None],
    root: DeviceRoot,
    physical_root: PurePosixPath,
    state: _ProofState,
    limits: FlatProofLimits,
) -> None:
    before = await gateway.stat(str(physical_root))
    if before is None:
        state.issues.append(_issue(str(physical_root), ScanIssueKind.NOT_FOUND, "root is missing"))
        return
    if symlink_mode(before.mode):
        state.issues.append(_issue(str(physical_root), ScanIssueKind.UNSAFE_OBJECT, "root is a symlink"))
        return
    if not before.is_directory:
        state.issues.append(_issue(str(physical_root), ScanIssueKind.UNSUPPORTED_OBJECT, "root is not a directory"))
        return
    stack = [physical_root]
    while stack:
        directory = stack.pop()
        if state.directories >= limits.max_directories:
            state.issues.append(
                _issue(str(directory), ScanIssueKind.IO_ERROR, "flat proof exceeded the directory budget")
            )
            return
        state.directories += 1
        before_dir = await gateway.stat(str(directory))
        if before_dir is None or not before_dir.is_directory or symlink_mode(before_dir.mode):
            state.issues.append(
                _issue(str(directory), ScanIssueKind.UNSAFE_OBJECT, "directory disappeared or is unsafe")
            )
            continue
        command = f"find {quote(str(directory))} -mindepth 1 -maxdepth 1 -print0"
        try:
            result = await gateway.shell_bounded(
                command,
                timeout=limits.shell_seconds,
                max_bytes=limits.max_bytes,
            )
        except AdbDeviceError as exc:
            state.issues.append(_issue(str(directory), ScanIssueKind.IO_ERROR, f"flat proof unavailable: {exc}"))
            continue
        if result.status != 0:
            state.issues.append(
                _issue(str(directory), ScanIssueKind.IO_ERROR, f"find failed with status {result.status}")
            )
            continue
        children, problem = _parse_find(result.output, directory)
        if problem is not None:
            state.issues.append(_issue(str(directory), ScanIssueKind.IO_ERROR, problem))
            continue
        after_dir = await gateway.stat(str(directory))
        if not _same_directory(before_dir, after_dir):
            state.issues.append(_issue(str(directory), ScanIssueKind.UNSAFE_OBJECT, "directory changed during listing"))
            continue
        for child in children:
            state.children += 1
            if state.children > limits.max_children:
                state.issues.append(
                    _issue(str(directory), ScanIssueKind.IO_ERROR, "flat proof exceeded the child budget")
                )
                return
            await _observe_child(gateway, device, path_map, mapping, root, child, state, limits, stack)
    after_root = await gateway.stat(str(physical_root))
    if not _same_directory(before, after_root):
        state.issues.append(
            _issue(str(physical_root), ScanIssueKind.UNSAFE_OBJECT, "root changed during the flat proof")
        )


async def _observe_child(
    gateway: AdbGateway,
    device: Device,
    path_map: AndroidPathMap,
    mapping: dict[str, PurePosixPath | None],
    current_root: DeviceRoot,
    child: PurePosixPath,
    state: _ProofState,
    limits: FlatProofLimits,
    stack: list[PurePosixPath],
) -> None:
    try:
        observed = await gateway.stat(str(child))
    except AdbDeviceError as exc:
        state.issues.append(_issue(str(child), ScanIssueKind.ACCESS_DENIED, f"child stat failed: {exc}"))
        return
    if observed is None:
        state.issues.append(_issue(str(child), ScanIssueKind.NOT_FOUND, "child disappeared during the flat proof"))
        return
    configured = path_map.configured(child, mapping)
    if configured is None:
        state.issues.append(_issue(str(child), ScanIssueKind.UNSAFE_OBJECT, "child is outside configured roots"))
        return
    if contains_reserved_component(configured):
        return
    if _paths.is_excluded(device, configured):
        return
    owner = _paths.matching_root(device, configured)
    if owner is None:
        state.issues.append(_issue(str(configured), ScanIssueKind.UNSAFE_OBJECT, "child has no configured root"))
        return
    if owner.raw != current_root.raw:
        # A nested configured root is walked by its own proof job.
        return
    if symlink_mode(observed.mode):
        state.issues.append(_issue(str(configured), ScanIssueKind.UNSAFE_OBJECT, "symlink is not allowed"))
        return
    if observed.is_directory:
        stack.append(child)
        return
    if not observed.is_regular:
        state.issues.append(_issue(str(configured), ScanIssueKind.UNSUPPORTED_OBJECT, "not a regular file"))
        return

    try:
        entry = TrackSnapshot(
            location=DeviceLocation(device_id=device.device_id, raw_path=str(configured)),
            size=observed.size,
            modified_at=observed.modified_at,
        )
    except (InvalidPathError, InvalidDeviceRootsError) as exc:
        state.issues.append(
            _issue(str(configured), ScanIssueKind.UNSUPPORTED_OBJECT, f"name cannot be represented: {exc}")
        )
        return
    state.entries.append(entry)


__all__ = ["DEFAULT_FLAT_LIMITS", "FlatProofLimits", "take_flat_proof"]
