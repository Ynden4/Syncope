"""Conflict filtering and physical target collision detection."""

from __future__ import annotations

from pathlib import PurePosixPath

from syncope.application.catalog_sync.scope.evidence import _make_conflict
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, path_key
from syncope.domain.paths.models import CanonicalPath, RelativePath
from syncope.domain.paths.normalize import location_in_root
from syncope.domain.sync.models import (
    FileStructureMode,
    ResolvedSyncScope,
    SyncAction,
    SyncConflict,
    SyncDeletePreview,
)


def _path_related(left: CanonicalPath, right: CanonicalPath) -> bool:
    if left.slot != right.slot:
        return False
    left_text = str(left.path.value)
    right_text = str(right.path.value)
    return (
        left_text == right_text
        or left_text.startswith(right_text.rstrip("/") + "/")
        or right_text.startswith(left_text.rstrip("/") + "/")
    )


def _raw_related(device: Device, left: str, right: str) -> bool:
    left_key = path_key(device.kind, left)
    right_key = path_key(device.kind, right)
    separator = "\\" if device.kind is DeviceKind.WINDOWS else "/"
    left_text = left_key.rstrip(separator)
    right_text = right_key.rstrip(separator)
    return (
        left_text == right_text
        or left_text.startswith(right_text + separator)
        or right_text.startswith(left_text + separator)
    )


def _filter_actions(
    candidates: list[SyncAction],
    conflicts: dict[tuple[str, str, str, str, str], SyncConflict],
    previews: list[SyncDeletePreview],
    left: Device,
    right: Device,
    scope: ResolvedSyncScope,
    structure_mode: FileStructureMode,
) -> tuple[list[SyncAction], list[SyncConflict]]:
    """Remove every candidate that could touch a conflicted component.

    Canonical paths are compared case-insensitively when Windows participates;
    physical evidence, preview targets and projected flat/preserve destination
    paths reserve their raw locations. Target/source collisions block the whole
    transitive connected component.
    """

    def device_for(device_id: DeviceId) -> Device:
        return left if device_id == left.device_id else right

    windows = left.kind is DeviceKind.WINDOWS or right.kind is DeviceKind.WINDOWS
    slot_scopes = {item.slot: item for item in scope.slots}

    def canonical_related(first: CanonicalPath, second: CanonicalPath) -> bool:
        if first.slot != second.slot:
            return False
        first_text = str(first.path.value)
        second_text = str(second.path.value)
        if windows:
            first_text = first_text.lower()
            second_text = second_text.lower()
        return (
            first_text == second_text
            or first_text.startswith(second_text.rstrip("/") + "/")
            or second_text.startswith(first_text.rstrip("/") + "/")
        )

    blocked_canonicals = [conflict.path for conflict in conflicts.values() if conflict.path.path.value.parts]
    blocked_canonicals.extend(preview.path for preview in previews)
    blocked_locations: list[tuple[DeviceId, str]] = []
    for conflict in conflicts.values():
        for evidence in (*conflict.left_evidence, *conflict.right_evidence):
            blocked_locations.append((evidence.location.device_id, evidence.location.raw_path))
    for preview in previews:
        blocked_locations.append((preview.target.location.device_id, preview.target.location.raw_path))

    def add_projected(path: CanonicalPath) -> None:
        slot_scope = slot_scopes.get(path.slot)
        if slot_scope is None:
            return
        target_path = path
        if structure_mode is FileStructureMode.FLAT:
            target_path = CanonicalPath(path.slot, RelativePath(PurePosixPath(path.path.value.name)))
        for side, target_root in (
            (left, slot_scope.left_target),
            (right, slot_scope.right_target),
        ):
            if target_root is None:
                continue
            try:
                location = location_in_root(target_path, side, target_root)
            except Exception:
                continue
            blocked_locations.append((side.device_id, location.raw_path))

    for blocked in blocked_canonicals:
        add_projected(blocked)

    def action_blocked(action: SyncAction) -> bool:
        if any(canonical_related(action.path, blocked) for blocked in blocked_canonicals):
            return True
        source = action.source
        for device_id, raw in blocked_locations:
            device = device_for(device_id)
            if action.target.device_id == device_id and _raw_related(device, action.target.raw_path, raw):
                return True
            if source is not None and source.device_id == device_id and _raw_related(device, source.raw_path, raw):
                return True
        return False

    kept = [action for action in candidates if not action_blocked(action)]

    def collides(first: SyncAction, second: SyncAction) -> bool:
        first_target = device_for(first.target.device_id)
        if first.target.device_id == second.target.device_id and _raw_related(
            first_target, first.target.raw_path, second.target.raw_path
        ):
            return True
        second_source = second.source
        assert second_source is not None
        if first.target.device_id == second_source.device_id and _raw_related(
            first_target, first.target.raw_path, second_source.raw_path
        ):
            return True
        second_target = device_for(second.target.device_id)
        first_source = first.source
        assert first_source is not None
        return first_source.device_id == second.target.device_id and _raw_related(
            second_target, first_source.raw_path, second.target.raw_path
        )

    extra: list[SyncConflict] = []
    removed: set[int] = set()
    for index in range(len(kept)):
        if index in removed:
            continue
        component = {index}
        stack = [index]
        while stack:
            current = stack.pop()
            for other_index, other in enumerate(kept):
                if other_index in component or other_index in removed:
                    continue
                if collides(kept[current], other):
                    component.add(other_index)
                    stack.append(other_index)
        if len(component) > 1:
            removed.update(component)
            for component_index in component:
                extra.append(
                    _make_conflict(
                        kept[component_index].path,
                        left.device_id,
                        right.device_id,
                        (),
                        (),
                        "target_collision",
                    )
                )
    kept = [action for index, action in enumerate(kept) if index not in removed]
    return kept, extra


__all__ = [
    "_filter_actions",
]
