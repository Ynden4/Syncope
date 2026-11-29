"""Matching rendering."""

from __future__ import annotations

from typing import Any

from syncope.application.dto.tasks import MatchingTaskProgress, escape_control
from syncope.application.matching.ports import MatchingOutcome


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


__all__ = ["format_matching_progress", "format_matching_report", "matching_report_json"]
