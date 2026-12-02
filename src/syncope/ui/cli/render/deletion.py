"""Text rendering for explicit deletion results."""

from __future__ import annotations

from syncope.application.deletion.models import DeleteDbResult, DeletionArtifact, DeletionResult
from syncope.application.dto.tasks import escape_control


def format_deletion_artifact(artifact: DeletionArtifact) -> str:
    lines = [
        f"deletion plan {artifact.plan_id}",
        f"mode: {artifact.mode}",
        f"selected: {escape_control(artifact.selected_id)}",
        f"tracks: {', '.join(escape_control(item) for item in artifact.track_ids) or '-'}",
        f"unlinks: {len(artifact.unlinks)}",
        f"playlist rewrites: {sum(guard.output is not None for guard in artifact.playlists)}",
        f"matches: {len(artifact.matches)}",
        f"warnings: {', '.join(artifact.warnings) or '-'}",
    ]
    for guard in artifact.playlists:
        if guard.output is not None:
            lines.append(
                f"  m3u8 {escape_control(guard.original.location.raw_path)} removed_lines={list(guard.removed_lines)}"
            )
    for target in artifact.unlinks:
        lines.append(f"  unlink {escape_control(target.location.raw_path)}")
    for step in artifact.steps():
        if step.kind == "rewrite_m3u8":
            continue
        lines.append(f"  {step.index}: {step.kind}")
    return "\n".join(lines)


def format_deletion_result(result: DeletionResult) -> str:
    lines = [
        f"deletion plan {result['plan_id']}",
        f"mode: {result['mode']}",
        f"selected: {escape_control(result['selected_id'])}",
        f"complete: {'yes' if result['complete'] else 'no'}",
        f"warnings: {', '.join(result['warnings']) or '-'}",
    ]
    for step in result["steps"]:
        target = step["path"] or "-"
        details = []
        if step["removed_lines"]:
            details.append(f"lines={step['removed_lines']}")
        if step["code"]:
            details.append(step["code"])
        if step["observation"]:
            details.append(step["observation"])
        suffix = f" ({', '.join(details)})" if details else ""
        lines.append(f"  {step['index']}: {step['kind']} {escape_control(target)} [{step['state']}]{suffix}")
    return "\n".join(lines)


def format_delete_db(result: DeleteDbResult) -> str:
    state = "removed" if result["removed"] else "not found"
    return f"{result['kind']} {escape_control(result['id'])}: {state}"


__all__ = ["format_delete_db", "format_deletion_artifact", "format_deletion_result"]
