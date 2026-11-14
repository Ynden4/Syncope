"""Plain-text and JSON rendering for the CLI (ADR-0026).

Technical English messages only; Fluent localization is outside this slice.
All dynamic text is escaped so control characters cannot spoof the terminal.
JSON mode writes exactly one document to stdout; progress and logs go to stderr.
"""

from __future__ import annotations

import json
from typing import Any

from syncope.application.dto.devices import DeviceCard
from syncope.application.dto.serialization import card_to_dict, event_to_dict, record_to_dict
from syncope.application.dto.tasks import TaskEvent, TaskProgress, TaskRecord, TaskState, escape_control

EXIT_OK = 0
EXIT_INVALID = 2
EXIT_PARTIAL = 3
EXIT_FAILURE = 4
EXIT_BUSY = 5
EXIT_CANCELLED = 130


def dump_json(value: Any) -> str:
    """One stable JSON document."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _ts(value: object) -> str:
    return "-" if value is None else str(value)


def format_progress(task_id: str, progress: TaskProgress) -> str:
    """Monotonic counters without an invented percentage."""
    location = progress.path or progress.root or ""
    suffix = f" {escape_control(location)}" if location else ""
    return f"[{task_id}] directories={progress.directories} files={progress.files} issues={progress.issues}{suffix}"


def format_device_line(card: DeviceCard) -> str:
    """One registry row."""
    entry = card.entry
    last = "-"
    if card.last_scan is not None:
        scan = card.last_scan
        summary = scan.summary
        counters = "-" if summary is None else f"files={summary.files} issues={summary.issues}"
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


def format_task_line(record: TaskRecord) -> str:
    """One history row."""
    summary = record.summary
    counters = "-" if summary is None else f"files={summary.files} dirs={summary.directories} issues={summary.issues}"
    complete = record.complete
    completeness = "-" if complete is None else ("partial" if not complete else "complete")
    return (
        f"{record.task_id.value}  {record.kind.value}  device={record.device_id.value}  "
        f"state={record.state.value}  {completeness}  {counters}  created={record.created_at.isoformat()}"
    )


def format_task(record: TaskRecord) -> str:
    """Detailed task view including bounded diagnostics."""
    lines = [format_task_line(record)]
    lines.append(f"version: {record.version}")
    lines.append(
        f"started: {_ts(record.started_at)}  finished: {_ts(record.finished_at)}  updated: {record.updated_at}"
    )
    if record.progress is not None:
        lines.append("progress: " + format_progress(record.task_id.value, record.progress).split("] ", 1)[-1])
    if record.summary is not None:
        summary = record.summary
        lines.append(f"duration_seconds: {summary.duration_seconds:.3f}")
        lines.append(f"dropped_diagnostics: {summary.dropped_diagnostics}")
        for item in summary.diagnostics:
            lines.append(f"  issue [{item.kind}] {escape_control(item.path)}: {escape_control(item.message)}")
    if record.error is not None:
        lines.append(f"error [{record.error.code}]: {escape_control(record.error.message)}")
    if record.state is TaskState.INTERRUPTED:
        lines.append("the task was interrupted by executor loss; it was not cancelled by a user and was not retried")
    return "\n".join(lines)


def format_event(event: TaskEvent) -> str:
    """One durable event row."""
    payload = json.dumps(dict(event.payload), ensure_ascii=False, sort_keys=True)
    return f"{event.sequence}  {event.timestamp.isoformat()}  {event.event_type.value}  {escape_control(payload)}"


def scan_exit_code(record: TaskRecord) -> int:
    """Map a terminal scan state to the documented exit code."""
    if record.state is TaskState.SUCCEEDED:
        return EXIT_OK if record.complete else EXIT_PARTIAL
    if record.state is TaskState.CANCELLED:
        return EXIT_CANCELLED
    return EXIT_FAILURE


def task_json(record: TaskRecord) -> dict[str, Any]:
    """JSON payload of one task."""
    return record_to_dict(record)


def devices_json(cards: tuple[DeviceCard, ...]) -> dict[str, Any]:
    """JSON payload of the registry listing."""
    return {"devices": [card_to_dict(card) for card in cards]}


def events_json(events: tuple[TaskEvent, ...]) -> dict[str, Any]:
    """JSON payload of the journal listing."""
    return {"events": [event_to_dict(event) for event in events]}
