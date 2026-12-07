"""Freeze the sync request scope from configured device roots (ADR-0030).

`--pair` means exactly the two physical roots of one directory pair, never every
mirror of its slot. Without `--pair` the selected slots are the union of the two
devices' configured slots. YAML ordering never chooses a target root: the
designated `Device.target_root` wins, then the only root of that slot, otherwise
the slot has no target and a copy that needs it is refused with a typed reason.
"""

from __future__ import annotations

from syncope.application.errors import InvalidRequestError
from syncope.application.settings.pairs import DirectoryPairs
from syncope.domain.devices.models import Device, DeviceRoot, RootRole, path_key, track_roots
from syncope.domain.sync.models import ResolvedSyncScope, SyncSlotScope


def _roots_for(device: Device, slot: str) -> tuple[DeviceRoot, ...]:
    return tuple(root for root in track_roots(device) if root.slot == slot)


def _target_for(device: Device, roots: tuple[DeviceRoot, ...], slot: str) -> DeviceRoot | None:
    if not roots:
        return None
    target = device.target_root
    if target is not None and target.slot == slot and target in roots and RootRole.TRACKS in target.roles:
        return target
    if len(roots) == 1:
        return roots[0]
    return None


def _slot_scope(left: Device, right: Device, slot: str) -> SyncSlotScope:
    left_roots = _roots_for(left, slot)
    right_roots = _roots_for(right, slot)
    return SyncSlotScope(
        slot=slot,
        left_roots=left_roots,
        right_roots=right_roots,
        left_target=_target_for(left, left_roots, slot),
        right_target=_target_for(right, right_roots, slot),
    )


def _configured_root(device: Device, slot: str, raw: str) -> DeviceRoot:
    key = path_key(device.kind, raw)
    for root in track_roots(device):
        if root.slot == slot and path_key(device.kind, root.raw) == key:
            return root
    raise InvalidRequestError(
        f"directory pair root {raw!r} is not a configured tracks-role {slot!r} root of device {device.device_id.value!r}"
    )


def resolve_sync_scope(
    left: Device,
    right: Device,
    pairs: DirectoryPairs,
    *,
    slot: str | None,
    pair_id: str | None,
) -> ResolvedSyncScope:
    """Validate the request before any transport is acquired and freeze its scope."""
    if left.device_id == right.device_id:
        raise InvalidRequestError("sync requires two different devices")
    if left.kind is right.kind:
        raise InvalidRequestError("sync requires devices of different kinds")
    if slot is not None and pair_id is not None:
        raise InvalidRequestError("--slot and --pair are mutually exclusive")
    if slot is not None and (not isinstance(slot, str) or not slot.strip()):
        raise InvalidRequestError("sync slot must be a non-empty string")
    if pair_id is not None and (not isinstance(pair_id, str) or not pair_id.strip()):
        raise InvalidRequestError("sync pair id must be a non-empty string")

    if pair_id is not None:
        pair = next((item for item in pairs.pairs if item.id == pair_id), None)
        if pair is None:
            raise InvalidRequestError(f"unknown directory pair id: {pair_id!r}")
        left_raw = pair.paths.get(left.device_id.value)
        right_raw = pair.paths.get(right.device_id.value)
        if left_raw is None or right_raw is None:
            raise InvalidRequestError(f"directory pair {pair_id!r} must contain both selected devices")
        left_root = _configured_root(left, pair.slot, left_raw)
        right_root = _configured_root(right, pair.slot, right_raw)
        return ResolvedSyncScope(
            mode="pair",
            pair_id=pair.id,
            slots=(
                SyncSlotScope(
                    slot=pair.slot,
                    left_roots=(left_root,),
                    right_roots=(right_root,),
                    left_target=left_root,
                    right_target=right_root,
                ),
            ),
        )

    configured_slots = sorted({root.slot for root in track_roots(left)} | {root.slot for root in track_roots(right)})
    if not configured_slots:
        raise InvalidRequestError("the selected devices have no configured track roots")
    if slot is not None:
        if slot not in configured_slots:
            raise InvalidRequestError(f"slot {slot!r} is not configured on either selected device")
        return ResolvedSyncScope(
            mode="slot",
            slot=slot,
            slots=(_slot_scope(left, right, slot),),
        )
    return ResolvedSyncScope(
        mode="all",
        slots=tuple(_slot_scope(left, right, name) for name in configured_slots),
    )


__all__ = ["resolve_sync_scope"]
