"""Plain-text and JSON rendering for the CLI (ADR-0026).

Technical English messages only; Fluent localization is outside this slice.
All dynamic text is escaped so control characters cannot spoof the terminal.
JSON mode writes exactly one document to stdout; progress and logs go to stderr.
"""

from __future__ import annotations

import json
from typing import Any

from syncope.application.dto.devices import DeviceCard
from syncope.application.dto.playlists import PlaylistDetails, PlaylistHeader
from syncope.application.dto.serialization import card_to_dict, event_to_dict, record_to_dict
from syncope.application.dto.tasks import (
    CatalogTaskProgress,
    CatalogTaskSummary,
    MatchingTaskProgress,
    MatchingTaskSummary,
    PlaylistSyncTaskProgress,
    PlaylistSyncTaskSummary,
    PlaylistTaskProgress,
    PlaylistTaskSummary,
    SyncTaskProgress,
    SyncTaskSummary,
    TaskEvent,
    TaskProgress,
    TaskRecord,
    TaskState,
    TaskSummary,
    escape_control,
)
from syncope.application.matching.ports import MatchingOutcome
from syncope.application.playlists.sync.models import (
    FrozenPlaylistPlan,
    PlaylistSyncStepRecord,
)
from syncope.application.sync.ports import StoredSyncPlan, SyncStepRecord, SyncStepState
from syncope.domain.sync.models import FrozenSyncPlan
from syncope.domain.tracks.models import Track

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
    if progress.path:
        suffix = f" path={escape_control(progress.path)}"
    elif progress.root:
        suffix = f" root={escape_control(progress.root)}"
    else:
        suffix = ""
    return f"[{task_id}] directories={progress.directories} files={progress.files} issues={progress.issues}{suffix}"


def format_catalog_progress(task_id: str, progress: CatalogTaskProgress) -> str:
    """Catalog counters committed with the latest batch."""
    suffix = f" path={escape_control(progress.path)}" if progress.path else ""
    return (
        f"[{task_id}] scanned={progress.scanned} eligible={progress.eligible} processed={progress.processed} "
        f"created={progress.created} updated={progress.updated} skipped={progress.skipped} "
        f"metadata_errors={progress.metadata_errors} hash_errors={progress.hash_errors}{suffix}"
    )


def format_playlist_progress(task_id: str, progress: PlaylistTaskProgress) -> str:
    """Playlist counters committed with the latest file checkpoint."""
    suffix = f" path={escape_control(progress.path)}" if progress.path else ""
    return (
        f"[{task_id}] scanned={progress.scanned} candidates={progress.candidates} "
        f"processed={progress.processed} created={progress.created} updated={progress.updated} "
        f"skipped={progress.skipped} entries_resolved={progress.entries_resolved} "
        f"entries_skipped={progress.entries_skipped}{suffix}"
    )


def format_matching_progress(task_id: str, progress: MatchingTaskProgress) -> str:
    """Matching counters; the candidate graph is not printed while running."""
    return (
        f"[{task_id}] local={progress.local_loaded} remote={progress.remote_loaded} "
        f"checks={progress.rule_checks} candidates={progress.candidate_pairs} "
        f"accepted={progress.accepted} rejected={progress.rejected} "
        f"unmatched={progress.unmatched_local}/{progress.unmatched_remote}"
    )


def format_matching_report(outcome: MatchingOutcome) -> str:
    """Scope, counts, deterministic candidates with evidence and unmatched ids."""
    scope = outcome.scope
    pair = "-" if scope.pair_id is None else escape_control(scope.pair_id)
    lines = [
        f"scope: local={scope.local_device_id.value} remote={scope.remote_device_id.value} "
        f"pair={pair} mode={scope.scope}",
    ]
    progress = outcome.progress
    lines.append(f"loaded: local={progress.local_loaded} remote={progress.remote_loaded} checks={progress.rule_checks}")
    lines.append(f"candidates: {progress.candidate_pairs} accepted={progress.accepted} rejected={progress.rejected}")
    lines.append(f"unmatched: local={progress.unmatched_local} remote={progress.unmatched_remote}")
    if outcome.candidates:
        lines.append("candidate list:")
        for candidate in outcome.candidates:
            lines.append(
                f"  {escape_control(candidate.local_track_id.value)} -> "
                f"{escape_control(candidate.remote_track_id.value)} "
                f"score={candidate.weighted_score:.6f} accepted={candidate.accepted}"
            )
            for evidence in candidate.evidence:
                lines.append(
                    f"    [{escape_control(str(evidence.rule_id))}] {escape_control(str(evidence.kind))} "
                    f"score={evidence.score:.6f}"
                )
    for label, tracks in (
        ("unmatched_local", outcome.report.unmatched_local),
        ("unmatched_remote", outcome.report.unmatched_remote),
    ):
        if tracks:
            lines.append(f"{label}:")
            lines.extend(f"  {escape_control(track.track_id.value)}" for track in tracks)
    return "\n".join(lines)


def matching_report_json(outcome: MatchingOutcome) -> dict[str, Any]:
    """Transient report JSON: no raw tags, paths, digests or repeated track payloads."""
    return {
        "version": 1,
        "candidates": [
            {
                "local_track_id": candidate.local_track_id.value,
                "remote_track_id": candidate.remote_track_id.value,
                "score": candidate.weighted_score,
                "accepted": candidate.accepted,
                "evidence": [
                    {
                        "rule_id": str(evidence.rule_id),
                        "kind": str(evidence.kind),
                        "score": evidence.score,
                    }
                    for evidence in candidate.evidence
                ],
            }
            for candidate in outcome.candidates
        ],
        "unmatched_local": [track.track_id.value for track in outcome.report.unmatched_local],
        "unmatched_remote": [track.track_id.value for track in outcome.report.unmatched_remote],
    }


def format_playlist_line(header: PlaylistHeader) -> str:
    """One playlist row: stable id, device, format, count and filename."""
    return (
        f"{header.playlist_id.value}  device={header.device_id.value}  {header.format.value}  "
        f"tracks={header.track_count}  {escape_control(header.filename)}  "
        f"{escape_control(header.raw_path)}"
    )


def format_playlist(details: PlaylistDetails) -> str:
    """Playlist header plus ordered `(position, track_id)` entries."""
    header = details.header
    lines = [format_playlist_line(header)]
    lines.append(f"name: {escape_control(header.name)}")
    lines.append(f"relative_path: {escape_control(header.relative_path)}")
    if not details.entries:
        lines.append("entries: none")
        return "\n".join(lines)
    lines.append("entries:")
    for entry in details.entries:
        lines.append(f"  {entry.position}: {entry.track_id.value}")
    return "\n".join(lines)


def format_track_line(track: Track) -> str:
    """One catalog row: stable id, format, duration and primary filename."""
    tags = track.tags
    artist = escape_control(tags.artist) if tags.artist else "-"
    title = escape_control(tags.title) if tags.title else "-"
    track_format = "-" if tags.format is None else tags.format.value
    deleted = " deleted" if track.is_deleted else ""
    return (
        f"{track.track_id.value}  {track_format}  {track.duration.get_duration_text()}  "
        f"{artist} - {title}  {escape_control(track.filename)}{deleted}"
    )


def format_track(track: Track) -> str:
    """Detailed track view including per-location observations."""
    lines = [format_track_line(track)]
    lines.append(f"meta_hash: {track.meta_hash.value}")
    if track.tags.album is not None:
        lines.append(f"album: {escape_control(track.tags.album)}")
    if track.tags.album_artist is not None:
        lines.append(f"album_artist: {escape_control(track.tags.album_artist)}")
    if track.tags.year is not None:
        lines.append(f"year: {track.tags.year}")
    if track.tags.bitrate is not None:
        lines.append(f"bitrate: {track.tags.bitrate}")
    if track.tags.raw_tags:
        rendered = "; ".join(
            f"{escape_control(key)}={' | '.join(escape_control(value) for value in values)}"
            for key, values in track.tags.raw_tags
        )
        lines.append(f"raw_tags: {rendered}")
    observations = {item.location: item for item in track.observations}
    if track.locations is None:
        lines.append("locations: not scanned")
    elif not track.locations:
        lines.append("locations: none")
    else:
        lines.append("locations:")
        for location in sorted(track.locations, key=lambda item: (item.device_id.value, item.raw_path)):
            lines.append(f"  - [{location.device_id.value}] {escape_control(location.raw_path)}")
            observation = observations.get(location)
            if observation is None:
                lines.append("    facts: unknown (legacy)")
                continue
            lines.append(
                f"    size={observation.size} mtime={observation.modified_at.isoformat()} "
                f"observed={observation.last_observed_at.isoformat()} task={observation.source_task_id}"
            )
            lines.append(
                f"    fast_hash={'yes' if observation.fast_hash else 'no'} "
                f"full_hash={'yes' if observation.full_hash else 'no'}"
            )
    return "\n".join(lines)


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


def format_task_line(record: TaskRecord) -> str:
    """One history row."""
    summary = record.summary
    if isinstance(summary, MatchingTaskSummary):
        counters = (
            f"candidates={summary.candidate_pairs} accepted={summary.accepted} rejected={summary.rejected} "
            f"unmatched={summary.unmatched_local}/{summary.unmatched_remote}"
        )
    elif isinstance(summary, CatalogTaskSummary):
        counters = (
            f"scanned={summary.scanned} created={summary.created} updated={summary.updated} skipped={summary.skipped}"
        )
    elif isinstance(summary, PlaylistTaskSummary):
        counters = (
            f"scanned={summary.scanned} candidates={summary.candidates} created={summary.created} "
            f"updated={summary.updated} skipped={summary.skipped} "
            f"entries={summary.entries_resolved}/{summary.entries_resolved + summary.entries_skipped}"
        )
    elif isinstance(summary, SyncTaskSummary):
        counters = (
            f"actions={summary.actions_total} completed={summary.completed} failed={summary.failed} "
            f"uncertain={summary.uncertain} conflicts={summary.conflicts}"
        )
    elif isinstance(summary, PlaylistSyncTaskSummary):
        counters = (
            f"pairs={summary.pairs_done}/{summary.pairs_total} writes={summary.writes_done}/{summary.writes_total} "
            f"blocked_pairs={summary.blocked_pairs} duplicates={summary.duplicates_reported}"
        )
    else:
        counters = (
            "-" if summary is None else f"files={summary.files} dirs={summary.directories} issues={summary.issues}"
        )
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
        if isinstance(record.progress, MatchingTaskProgress):
            lines.append(
                "progress: " + format_matching_progress(record.task_id.value, record.progress).split("] ", 1)[-1]
            )
        elif isinstance(record.progress, PlaylistTaskProgress):
            lines.append(
                "progress: " + format_playlist_progress(record.task_id.value, record.progress).split("] ", 1)[-1]
            )
        elif isinstance(record.progress, CatalogTaskProgress):
            lines.append(
                "progress: " + format_catalog_progress(record.task_id.value, record.progress).split("] ", 1)[-1]
            )
        elif isinstance(record.progress, PlaylistSyncTaskProgress):
            lines.append(
                f"progress: pairs={record.progress.pairs_done}/{record.progress.pairs_total} "
                f"writes={record.progress.writes_done}/{record.progress.writes_total} "
                f"blocked_pairs={record.progress.blocked_pairs}"
            )
        elif isinstance(record.progress, SyncTaskProgress):
            lines.append(
                f"progress: actions={record.progress.actions_total} completed={record.progress.completed} "
                f"failed={record.progress.failed} uncertain={record.progress.uncertain} "
                f"conflicts={record.progress.conflicts}"
            )
        else:
            lines.append("progress: " + format_progress(record.task_id.value, record.progress).split("] ", 1)[-1])
    if record.summary is not None:
        summary = record.summary
        lines.append(f"duration_seconds: {summary.duration_seconds:.3f}")
        lines.append(f"dropped_diagnostics: {summary.dropped_diagnostics}")
        if isinstance(summary, PlaylistSyncTaskSummary):
            for sync_item in summary.diagnostics:
                location = "" if sync_item.device_id is None else f" {escape_control(sync_item.device_id)}"
                if sync_item.line is not None:
                    location = f"{location}:{sync_item.line}"
                lines.append(f"  issue [{sync_item.code}]{location}: {escape_control(sync_item.message)}")
        elif isinstance(summary, PlaylistTaskSummary):
            lines.append(f"enumeration_complete: {summary.enumeration_complete}")
            for playlist_item in summary.diagnostics:
                location = escape_control(playlist_item.path)
                if playlist_item.line is not None:
                    location = f"{location}:{playlist_item.line}"
                lines.append(f"  diagnostic [{playlist_item.code}] {location}: {escape_control(playlist_item.message)}")
        else:
            label = "diagnostic" if isinstance(summary, CatalogTaskSummary) else "issue"
            for item in summary.diagnostics:
                lines.append(f"  {label} [{item.kind}] {escape_control(item.path)}: {escape_control(item.message)}")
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


def format_sync_progress(task_id: str, progress: SyncTaskProgress) -> str:
    """Physical action counters; no invented percentage."""
    return (
        f"[{task_id}] sync actions={progress.actions_total} completed={progress.completed} "
        f"failed={progress.failed} uncertain={progress.uncertain} conflicts={progress.conflicts}"
    )


def _sync_scope(plan: FrozenSyncPlan) -> str:
    if plan.scope.pair_id is not None:
        return f"pair={plan.scope.pair_id}"
    if plan.scope.slot is not None:
        return f"slot={plan.scope.slot}"
    return "all"


def format_sync_plan(record: TaskRecord, plan: FrozenSyncPlan, *, apply_available: bool) -> str:
    """Human dry-plan report including warnings, blockers and previews."""
    lines = [
        f"plan={plan.plan_id} task={record.task_id.value} topology={plan.topology.value} "
        f"leader={None if plan.leader_device_id is None else plan.leader_device_id.value} "
        f"structure={plan.structure_mode.value} scope={_sync_scope(plan)} apply_available={str(apply_available).lower()}",
        f"actions={len(plan.actions)} conflicts={len(plan.conflicts)} metadata_match={plan.counts.metadata_match} "
        f"content_match={plan.counts.content_match} complete={str(plan.observations_complete).lower()}",
    ]
    for slot_scope in plan.scope.pair_slots:
        left_roots = ", ".join(escape_control(root.raw) for root in slot_scope.left_roots) or "-"
        right_roots = ", ".join(escape_control(root.raw) for root in slot_scope.right_roots) or "-"
        left_target = "-" if slot_scope.left_target is None else escape_control(slot_scope.left_target.raw)
        right_target = "-" if slot_scope.right_target is None else escape_control(slot_scope.right_target.raw)
        lines.append(
            f"scope slot={slot_scope.slot} left_roots=[{left_roots}] right_roots=[{right_roots}] "
            f"left_target={left_target} right_target={right_target}"
        )
    for action in plan.actions:
        target = "-" if action.target is None else action.target.raw_path
        lines.append(f"copy {action.path.slot}/{action.path.path.value} -> {target}")
    for conflict in plan.conflicts:
        left = ", ".join(escape_control(item.location.raw_path) for item in conflict.left_evidence) or "-"
        right = ", ".join(escape_control(item.location.raw_path) for item in conflict.right_evidence) or "-"
        lines.append(
            f"conflict {conflict.path.slot}/{conflict.path.path.value} reason={conflict.reason} "
            f"resolution={conflict.resolution} left=[{left}] right=[{right}]"
        )
    for preview in plan.delete_previews:
        lines.append(f"would delete {preview.path.slot}/{preview.path.path.value} (not executed)")
    for blocker in plan.blockers:
        slot = "" if blocker.slot is None else f" slot={blocker.slot}"
        lines.append(f"blocked code={blocker.code}{slot}")
    for issue in plan.issues:
        path = "" if issue.path is None else f" path={escape_control(issue.path)}"
        lines.append(f"issue device={issue.device_id.value} code={issue.code}{path}")
    return "\n".join(lines)


def format_sync_apply(record: TaskRecord, summary: SyncTaskSummary) -> str:
    """Human apply report; deletion previews are explicitly not executed."""
    lines = [
        f"plan={summary.plan_id or '-'} task={record.task_id.value} state={record.state.value} "
        f"completed={summary.completed} failed={summary.failed} uncertain={summary.uncertain} "
        f"pending={max(summary.actions_total - summary.completed - summary.failed - summary.uncertain, 0)} "
        f"requires_new_plan={str(summary.requires_new_plan).lower()} blocked={str(summary.blocked).lower()}",
    ]
    for preview in summary.delete_previews:
        lines.append(f"would delete {escape_control(preview)} (not executed)")
    if record.error is not None:
        lines.append(f"error code={record.error.code} message={escape_control(record.error.message)}")
    return "\n".join(lines)


def format_sync_inspect(stored: StoredSyncPlan, steps: tuple[SyncStepRecord, ...]) -> str:
    """Read-only status of a stored plan and its durable steps."""
    plan = stored.plan
    done = sum(step.state is SyncStepState.DONE for step in steps)
    failed = sum(step.state is SyncStepState.FAILED for step in steps)
    uncertain = sum(step.state is SyncStepState.UNCERTAIN for step in steps)
    running = sum(step.state is SyncStepState.RUNNING for step in steps)
    pending = sum(step.state is SyncStepState.PENDING for step in steps)
    lines = [
        f"plan={plan.plan_id} plan_task={stored.plan_task_id.value} "
        f"apply_task={'-' if stored.apply_task_id is None else stored.apply_task_id.value} "
        f"actions={len(steps)} done={done} failed={failed} uncertain={uncertain} running={running} pending={pending}",
    ]
    for step in steps:
        code = "" if step.code is None else f" code={step.code}"
        observation = "" if step.observation is None else f" observation={step.observation.value}"
        lines.append(f"step {step.action_index} state={step.state.value}{code}{observation}")
    for preview in plan.delete_previews:
        lines.append(f"would delete {preview.path.slot}/{preview.path.path.value} (not executed)")
    return "\n".join(lines)


def format_playlist_sync_plan(plan: FrozenPlaylistPlan) -> str:
    """Human plan with pair modes, blockers, write targets and separate counters."""
    lines = [
        f"plan={plan.plan_id} pairs={len(plan.pairs)} writes={len(plan.writes)}",
    ]
    for pair in plan.pairs:
        leader = "-" if pair.leader_device_id is None else pair.leader_device_id.value
        state = "blocked" if pair.blocking else "clean"
        lines.append(
            f"pair {pair.pair_id} mode={pair.mode} leader={leader} "
            f"duplicates=left:{pair.left_duplicates},right:{pair.right_duplicates} {state}"
        )
        for issue in pair.issues:
            location = "" if issue.device_id is None else f" device={issue.device_id.value}"
            line = "" if issue.line is None else f" line={issue.line}"
            blocking = "blocking" if issue.blocking else "info"
            lines.append(f"  issue {issue.code} {blocking}{location}{line}")
        for duplicate in pair.duplicates:
            removed = "removed" if duplicate.removed else "kept"
            lines.append(
                f"  duplicate device={duplicate.device_id.value if duplicate.device_id else '-'} "
                f"kept={duplicate.kept_position} duplicate={duplicate.duplicate_position} "
                f"evidence={duplicate.evidence} {removed}"
            )
    for write in plan.writes:
        lines.append(
            f"write pair={write.pair_id} device={write.target.location.device_id.value} "
            f"path={escape_control(write.target.location.raw_path)} "
            f"entries={write.entries_before}->{write.entries_after} "
            f"merge_removed={write.merge_removed} duplicates_removed={write.duplicates_removed} "
            f"sha256={write.output_sha256}"
        )
    return "\n".join(lines)


def format_playlist_sync_apply(
    record: TaskRecord,
    plan: FrozenPlaylistPlan,
    steps: tuple[PlaylistSyncStepRecord, ...],
    summary: PlaylistSyncTaskSummary,
) -> str:
    """Human apply report with durable step states and rescan advice."""
    lines = [
        f"plan={plan.plan_id} task={record.task_id.value} state={record.state.value} "
        f"steps={len(steps)} done={sum(step.state.value == 'done' for step in steps)} "
        f"failed={sum(step.state.value == 'failed' for step in steps)} "
        f"uncertain={sum(step.state.value == 'uncertain' for step in steps)} "
        f"merge_removed={summary.merge_removed} duplicates_reported={summary.duplicates_reported} "
        f"duplicates_removed={summary.duplicates_removed}",
    ]
    writes = tuple(sorted(plan.writes, key=lambda write: (write.pair_id, write.target.location.device_id.value)))
    for index, step in enumerate(steps):
        write = writes[index] if index < len(writes) else None
        target = "" if write is None else f" device={write.target.location.device_id.value}"
        backup = "" if step.backup_sha256 is None else " backup=available"
        code = "" if step.code is None else f" code={step.code}"
        lines.append(f"  step {step.action_index} state={step.state.value}{target}{backup}{code}")
    pending_pairs = {
        writes[index].pair_id
        for index, step in enumerate(steps)
        if step.state.value == "pending" and index < len(writes)
    }
    for pair in plan.pairs:
        if pair.blocking or pair.pair_id in pending_pairs:
            reasons = ",".join(issue.code for issue in pair.issues) or "replace_unavailable"
            lines.append(f"blocked pair={pair.pair_id} reasons={reasons}")
    if record.error is not None:
        lines.append(f"error code={record.error.code} message={escape_control(record.error.message)}")
    if any(step.state.value == "done" for step in steps):
        devices = sorted(
            {
                writes[index].target.location.device_id.value
                for index, step in enumerate(steps)
                if step.state.value == "done" and index < len(writes)
            }
        )
        lines.append(f"rescan: playlists scan {' '.join(devices)}")
    return "\n".join(lines)


def task_json(record: TaskRecord) -> dict[str, Any]:
    """JSON payload of one task."""
    return record_to_dict(record)


def devices_json(cards: tuple[DeviceCard, ...]) -> dict[str, Any]:
    """JSON payload of the registry listing."""
    return {"devices": [card_to_dict(card) for card in cards]}


def events_json(events: tuple[TaskEvent, ...]) -> dict[str, Any]:
    """JSON payload of the journal listing."""
    return {"events": [event_to_dict(event) for event in events]}
