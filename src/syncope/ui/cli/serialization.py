"""JSON projections shared by CLI playlist commands."""

from __future__ import annotations

import json
from typing import cast

from syncope.application.dto.tasks import escape_control
from syncope.application.playlists.sync.codec import encode_plan as encode_playlist_plan
from syncope.application.playlists.sync.discovery import PlaylistPairProposal
from syncope.application.playlists.sync.models import FrozenPlaylistPlan, Issue


def _proposal_json(proposal: PlaylistPairProposal) -> dict[str, object]:
    return {
        "left": {
            "device_id": proposal.left.device_id.value,
            "path": escape_control(proposal.left.location.raw_path),
        },
        "right": {
            "device_id": proposal.right.device_id.value,
            "path": escape_control(proposal.right.location.raw_path),
        },
        "score_bps": proposal.score_bps,
        "matched_by": proposal.matched_by,
        "status": proposal.status,
    }


def _plan_json(plan: FrozenPlaylistPlan) -> dict[str, object]:
    """Plan wire without the raw M3U8 body."""
    payload = cast(dict[str, object], json.loads(encode_playlist_plan(plan)))
    writes = cast(list[dict[str, object]], payload.get("writes", ()))
    for write in writes:
        write.pop("output_utf8", None)
    return payload


def _issue_json(issue: Issue) -> dict[str, object]:
    return {
        "code": issue.code,
        "device_id": None if issue.device_id is None else issue.device_id.value,
        "line": issue.line,
        "blocking": issue.blocking,
    }


__all__ = ["_issue_json", "_plan_json", "_proposal_json"]
