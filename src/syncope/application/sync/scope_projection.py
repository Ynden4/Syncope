"""Stable JSON projection of a dry sync plan."""


from __future__ import annotations

from datetime import UTC

from syncope.domain.paths.models import DeviceLocation
from syncope.domain.sync.models import (
    SyncPlan,
)


def plan_to_dict(plan: SyncPlan) -> dict[str, object]:
    """Stable JSON projection for CLI and future plan persistence."""

    def location(value: DeviceLocation | None) -> dict[str, str] | None:
        return None if value is None else {"device_id": value.device_id.value, "path": value.raw_path}

    return {
        "version": 1,
        "plan_id": plan.plan_id,
        "created_at": None if plan.created_at is None else plan.created_at.astimezone(UTC).isoformat(),
        "topology": plan.topology.value,
        "leader_device_id": None if plan.leader_device_id is None else plan.leader_device_id.value,
        "structure_mode": plan.structure_mode.value,
        "scope_pair_id": plan.scope_pair_id,
        "scope_slot": plan.scope_slot,
        "source_fingerprint": plan.source_fingerprint,
        "target_fingerprint": plan.target_fingerprint,
        "config_fingerprint": plan.config_fingerprint,
        "algorithm_version": plan.algorithm_version,
        "actions": [
            {
                "kind": action.kind.value,
                "slot": action.path.slot,
                "path": str(action.path.path.value),
                "target": location(action.target),
                "source": location(action.source),
                "expected_size": action.expected_size,
                "expected_modified_at": (
                    None
                    if action.expected_modified_at is None
                    else action.expected_modified_at.astimezone(UTC).isoformat()
                ),
            }
            for action in plan.actions
        ],
        "conflicts": [
            {
                "slot": conflict.path.slot,
                "path": str(conflict.path.path.value),
                "left": conflict.left.value,
                "right": conflict.right.value,
                "left_location": location(conflict.left_location),
                "right_location": location(conflict.right_location),
                "reason": conflict.reason,
                "resolution": conflict.resolution,
            }
            for conflict in plan.conflicts
        ],
    }


__all__ = [
    "plan_to_dict",
]
