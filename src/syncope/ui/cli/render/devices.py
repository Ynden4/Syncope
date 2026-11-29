"""Device registry rendering."""

from __future__ import annotations

from typing import Any

from syncope.application.dto.devices import DeviceCard
from syncope.application.dto.serialization import card_to_dict
from syncope.application.dto.tasks import TaskSummary, escape_control


def format_device_line(card: DeviceCard) -> str:
    """One registry row."""
    entry = card.entry
    last = "-"
    if card.last_scan is not None:
        scan = card.last_scan
        summary = scan.summary
        counters = f"files={summary.files} issues={summary.issues}" if isinstance(summary, TaskSummary) else "-"
        last = f"{scan.state.value} at {scan.created_at.isoformat()} {counters}"
    status = "runnable" if card.runnable else f"unavailable ({escape_control(card.unavailable_reason or '')})"
    return (
        f"{entry.device_id.value}  kind={entry.kind.value}  enabled={entry.enabled}  "
        f"{status}  availability={card.availability.value}  last_scan={last}"
    )


def format_device_card(card: DeviceCard) -> str:
    """Detailed device descriptor with settings and historical state."""
    entry = card.entry
    lines = [format_device_line(card), f"name: {entry.name}"]
    if entry.serial is not None:
        lines.append(f"serial: {entry.serial}")
    lines.append(f"target_root: {entry.target_root.raw if entry.target_root is not None else '-'}")
    lines.append(f"scan_workers: {entry.options.workers}  progress_interval: {entry.options.progress_interval}s")
    lines.append(f"config_fingerprint: {entry.fingerprint}")
    lines.append("roots:")
    for root in entry.roots:
        lines.append(f"  - [{root.slot}] {escape_control(root.raw)}")
    if entry.excluded:
        lines.append("excluded:")
        for root in entry.excluded:
            lines.append(f"  - [{root.slot}] {escape_control(root.raw)}")
    if card.last_scan is not None:
        lines.append(f"last_scan_task: {card.last_scan.task_id.value}")
    return "\n".join(lines)


def devices_json(cards: tuple[DeviceCard, ...]) -> dict[str, Any]:
    """JSON payload of the registry listing."""
    return {"devices": [card_to_dict(card) for card in cards]}


__all__ = ["devices_json", "format_device_card", "format_device_line"]
