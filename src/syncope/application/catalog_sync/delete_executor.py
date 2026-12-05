"""Scoped proof, guarded dispatch and postcheck for one sync DELETE."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import PurePath, PurePosixPath, PureWindowsPath

from syncope.application.catalog_sync.errors import SyncDeleteFailedError, SyncDeleteUncertainError
from syncope.application.catalog_sync.ports import SyncRecoveryObservation
from syncope.application.dto.tasks import TaskError
from syncope.application.evidence import HashingBudget, full_sha256
from syncope.domain.devices.models import Device, DeviceKind, DeviceRoot, device_path, path_key
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.snapshots.models import SnapshotScopeKind, TrackSnapshot
from syncope.domain.sync.models import FrozenSyncPlan, SyncFileDelete


class SyncDeleteExecutor:
    """Single-DELETE precheck, dispatch and read-only observation."""

    async def precheck(
        self,
        delete: SyncFileDelete,
        plan: FrozenSyncPlan,
        leader: Device,
        leader_transport: BaseDevice,
        target_device: Device,
        target_transport: BaseDevice,
        *,
        budget: HashingBudget,
    ) -> TaskError | None:
        """Prove exact target facts and scoped absence before any DELETE dispatch."""
        if leader.device_id != delete.leader_device_id:
            return TaskError("sync_delete_absence_unproven", "delete leader does not match the sealed leader")
        if target_device.device_id != delete.target.location.device_id:
            return TaskError("sync_delete_target_changed", "delete target belongs to another device")
        try:
            current = await _observe_exact(target_transport, target_device, delete.target.location)
        except Exception as exc:
            return TaskError("sync_delete_target_changed", f"target observation failed: {type(exc).__name__}")
        if current is None:
            return TaskError("sync_delete_target_changed", "delete target is already absent")
        if current.size != delete.target.size or not _timestamp_matches(
            current.modified_at, delete.target.modified_at, target_device
        ):
            return TaskError("sync_delete_target_changed", "delete target facts changed")
        if delete.target.sha256 is not None:
            try:
                digest = await full_sha256(
                    target_transport,
                    target_device,
                    delete.target.location,
                    size=current.size,
                    modified_at=current.modified_at,
                    budget=budget,
                )
            except Exception as exc:
                return TaskError("sync_delete_target_changed", f"target digest failed: {type(exc).__name__}")
            if digest != delete.target.sha256:
                return TaskError("sync_delete_target_changed", "delete target digest changed")
        roots = _leader_roots(plan, delete)
        if not roots:
            return TaskError("sync_delete_absence_unproven", "delete leader has no selected roots")
        if delete.proof == "exact_locations":
            return await self._prove_exact_locations(delete, leader, leader_transport, roots)
        return await self._prove_recursive_names(delete, leader, leader_transport, roots)

    async def _prove_exact_locations(
        self,
        delete: SyncFileDelete,
        leader: Device,
        transport: BaseDevice,
        roots: tuple[DeviceRoot, ...],
    ) -> TaskError | None:
        relative = delete.path.path.value
        locations: list[DeviceLocation] = []
        for root in roots:
            joined: PurePath
            try:
                if leader.kind is DeviceKind.WINDOWS:
                    joined = PureWindowsPath(root.raw).joinpath(*relative.parts)
                else:
                    joined = PurePosixPath(root.raw).joinpath(*relative.parts)
            except Exception:
                return TaskError("sync_delete_absence_unproven", "cannot build a leader proof location")
            locations.append(DeviceLocation(leader.device_id, str(joined)))
        try:
            observations = await _observe_many_exact(transport, leader, tuple(locations))
        except Exception as exc:
            return TaskError("sync_delete_absence_unproven", f"leader proof failed: {type(exc).__name__}")
        if any(item is not None for item in observations):
            return TaskError("sync_delete_absence_unproven", "the leader still has the file in a selected root")
        return None

    async def _prove_recursive_names(
        self,
        delete: SyncFileDelete,
        leader: Device,
        transport: BaseDevice,
        roots: tuple[DeviceRoot, ...],
    ) -> TaskError | None:
        try:
            if leader.kind is DeviceKind.ANDROID:
                if not hasattr(transport, "take_flat_proof"):
                    return TaskError(
                        "sync_delete_absence_unproven",
                        "Android leader cannot prove a recursive inventory",
                    )
                result = await transport.take_flat_proof(roots)
            else:
                result = await transport.take_snapshot()
        except Exception as exc:
            return TaskError("sync_delete_absence_unproven", f"leader inventory failed: {type(exc).__name__}")
        snapshot = result.snapshot
        if (
            snapshot.device_id != leader.device_id
            or snapshot.kind is not leader.kind
            or snapshot.scope_kind is not SnapshotScopeKind.LIBRARY
            or snapshot.excluded
            or not snapshot.complete
            or result.issues
        ):
            return TaskError("sync_delete_absence_unproven", "leader inventory is incomplete")
        if leader.kind is DeviceKind.WINDOWS:
            covered = {path_key(leader.kind, raw) for raw in snapshot.scope}
            if not all(path_key(leader.kind, root.raw) in covered for root in roots):
                return TaskError("sync_delete_absence_unproven", "leader inventory did not cover selected roots")
        name = _basename(leader.kind, delete.target.location.raw_path)
        for entry in snapshot.entries:
            if not any(_within(entry.location.raw_path, root.raw, leader.kind) for root in roots):
                continue
            if _basename(leader.kind, entry.location.raw_path) == name:
                return TaskError("sync_delete_absence_unproven", "a same-named file remains in a leader root")
        return None

    async def dispatch(self, delete: SyncFileDelete, transport: BaseDevice) -> None:
        """Dispatch one guarded DELETE.

        Known pre-dispatch errors become `SyncDeleteFailedError`; unknown errors
        become `SyncDeleteUncertainError` and are never retried automatically.
        """
        expected = FilePrecondition(size=delete.target.size, modified_at=delete.target.modified_at)
        try:
            await transport.remove(delete.target.location, expected=expected)
        except Exception as exc:
            if _pre_dispatch_failure(exc):
                raise SyncDeleteFailedError(f"{type(exc).__name__}: {exc}") from exc
            raise SyncDeleteUncertainError(f"{type(exc).__name__}: {exc}") from exc

    async def observe(self, delete: SyncFileDelete, device: Device, transport: BaseDevice) -> SyncRecoveryObservation:
        try:
            current = await _observe_exact(transport, device, delete.target.location)
        except Exception:
            return SyncRecoveryObservation.UNKNOWN
        if current is None:
            return SyncRecoveryObservation.ABSENT_NOW
        if current.size == delete.target.size and _timestamp_matches(
            current.modified_at, delete.target.modified_at, device
        ):
            return SyncRecoveryObservation.MATCHES_EXPECTED
        return SyncRecoveryObservation.DIVERGENT


def _leader_roots(plan: FrozenSyncPlan, delete: SyncFileDelete) -> tuple[DeviceRoot, ...]:
    for slot in plan.scope.slots:
        if slot.slot != delete.path.slot:
            continue
        if delete.leader_device_id == plan.left_device_id:
            return slot.left_roots
        if delete.leader_device_id == plan.right_device_id:
            return slot.right_roots
    return ()


def _basename(kind: DeviceKind, raw: str) -> str:
    path = PureWindowsPath(raw) if kind is DeviceKind.WINDOWS else PurePosixPath(raw)
    name = path.name
    return name.casefold() if kind is DeviceKind.WINDOWS else name


def _within(raw: str, root: str, kind: DeviceKind) -> bool:
    try:
        return device_path(kind, raw).is_relative_to(device_path(kind, root))
    except Exception:
        return False


def _timestamp_matches(actual: datetime, expected: datetime, device: Device) -> bool:
    if device.kind is DeviceKind.WINDOWS:
        return actual.astimezone(UTC) == expected.astimezone(UTC)
    return int(actual.timestamp()) == int(expected.timestamp())


def _pre_dispatch_failure(exc: Exception) -> bool:
    """Mirror the deletion guard heuristic with the same conservative mapping.

    Known pre-dispatch tokens map to `FAILED`; anything else stays `UNCERTAIN`
    because a partial mutation may have happened.
    """
    text = f"{type(exc).__name__} {exc}".casefold()
    return any(
        token in text
        for token in (
            "precondition",
            "notfound",
            "unsafe",
            "invalid",
            "unsupported",
            "unavailable",
            "permission",
            "readonly",
        )
    )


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
        or len(snapshot.entries) > 1
    ):
        raise RuntimeError("targeted observation did not prove exact coverage")
    requested = {path_key(device.kind, location.raw_path)}
    if {path_key(device.kind, raw) for raw in snapshot.scope} != requested:
        raise RuntimeError("targeted observation covered a different location set")
    if snapshot.entries and path_key(device.kind, snapshot.entries[0].location.raw_path) not in requested:
        raise RuntimeError("targeted observation returned a different location")
    return snapshot.entries[0] if snapshot.entries else None


async def _observe_many_exact(
    transport: BaseDevice,
    device: Device,
    locations: tuple[DeviceLocation, ...],
) -> tuple[TrackSnapshot | None, ...]:
    result = await transport.take_snapshot_for(locations)
    snapshot = result.snapshot
    if (
        snapshot.device_id != device.device_id
        or snapshot.kind is not device.kind
        or snapshot.scope_kind is not SnapshotScopeKind.LOCATIONS
        or snapshot.excluded
        or not snapshot.complete
        or result.issues
    ):
        raise RuntimeError("targeted observation did not prove complete coverage")
    requested = {path_key(device.kind, location.raw_path) for location in locations}
    if {path_key(device.kind, raw) for raw in snapshot.scope} != requested:
        raise RuntimeError("targeted observation covered a different location set")
    found = {path_key(device.kind, item.location.raw_path): item for item in snapshot.entries}
    return tuple(found.get(path_key(device.kind, location.raw_path)) for location in locations)


__all__ = ["SyncDeleteExecutor"]
