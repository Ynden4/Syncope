"""Support helpers for playlist planning: translation, issues and payloads."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Sequence

from syncope.application.dto.devices import DeviceEntry
from syncope.application.playlists.sync.models import (
    AudioGuard,
    CopyProjection,
    DuplicateOccurrence,
    FrozenPairPlan,
    Issue,
    TrackOccurrence,
)
from syncope.application.playlists.sync.planner_models import FrozenPlaylistPair
from syncope.application.playlists.sync.reads import (
    PlaylistCopy,
    PlaylistSyncReads,
    TranslationContext,
)
from syncope.application.settings.pairs import PlaylistRef
from syncope.domain.devices.models import DeviceId, DeviceRoot, RootRole
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.playlists.paths import normalize_playlist_location
from syncope.exceptions import DomainError


async def _translate_or_project(
    reads: PlaylistSyncReads,
    occurrence: TrackOccurrence,
    context: TranslationContext,
    *,
    source_digest: str | None,
    projection: CopyProjection,
    destination_device_id: DeviceId,
) -> TrackOccurrence:
    """Use the sealed COPY target before any live destination lookup.

    A future COPY has no destination file or catalog owner yet, so the normal
    exact/matching translation cannot succeed; the sealed target is the only
    legitimate destination.
    """
    projected = projection.for_track(occurrence.track_id, destination_device_id)
    if projected is not None:
        return TrackOccurrence(
            location=projected.target,
            track_id=occurrence.track_id,
            line=occurrence.line,
            extinf=occurrence.extinf,
        )
    return await reads.translate_occurrence(
        occurrence,
        context,
        source_digest=source_digest,
    )


def _both_sides_playlist_missing(
    issues: Sequence[Issue],
    left_entry: DeviceEntry,
    right_entry: DeviceEntry,
) -> bool:
    """Whether the only blocking findings are the two proven absent playlists."""
    if not issues or any(issue.code != "playlist_missing" and issue.blocking for issue in issues):
        return False
    missing_devices = {
        issue.device_id.value for issue in issues if issue.code == "playlist_missing" and issue.device_id is not None
    }
    return missing_devices == {left_entry.device_id.value, right_entry.device_id.value}


def _exact_root(entry: DeviceEntry, raw: str) -> DeviceRoot | None:
    """The configured track root with exactly this raw spelling, or `None`."""
    if entry.device is None:
        return None
    return next(
        (root for root in entry.device.roots if root.raw == raw and RootRole.TRACKS in root.roles),
        None,
    )


def _issue(
    code: str,
    device_id: DeviceId | None,
    line: int | None,
    *,
    blocking: bool = True,
) -> Issue:
    return Issue(code=code, device_id=device_id, line=line, blocking=blocking)


def _issue_sort_key(issue: Issue) -> tuple[str, str, int]:
    return (issue.code, issue.device_id.value if issue.device_id is not None else "", issue.line or 0)


def _device_payload(entry: DeviceEntry) -> dict[str, object]:
    return {
        "id": entry.device_id.value,
        "kind": entry.kind.value,
        "fingerprint": entry.fingerprint,
        "roots": [(root.slot, root.raw, sorted(role.value for role in root.roles)) for root in entry.roots],
        "excluded": [(root.slot, root.raw) for root in entry.excluded],
        "target_root": None if entry.target_root is None else [entry.target_root.slot, entry.target_root.raw],
        "playlist_target_root": None
        if entry.playlist_target_root is None
        else [entry.playlist_target_root.slot, entry.playlist_target_root.raw],
    }


def _ref_payload(ref: PlaylistRef | None) -> dict[str, object] | None:
    if ref is None:
        return None
    return {"playlist_id": ref.playlist_id, "path": ref.path, "name": ref.name, "duplicates": ref.duplicates}


def _same_sequence(left: Sequence[TrackOccurrence], right: Sequence[TrackOccurrence]) -> bool:
    if len(left) != len(right):
        return False
    return all(
        location_keys(left_item.location).path_key == location_keys(right_item.location).path_key
        and left_item.extinf == right_item.extinf
        for left_item, right_item in zip(left, right, strict=True)
    )


def _merge_removed(original: Sequence[TrackOccurrence], proposed: Sequence[TrackOccurrence]) -> int:
    original_counts = Counter(location_keys(item.location).path_key for item in original)
    proposed_counts = Counter(location_keys(item.location).path_key for item in proposed)
    return sum(max(0, count - proposed_counts.get(key, 0)) for key, count in original_counts.items())


def _created_pair_plan(
    frozen: FrozenPlaylistPair,
    source_copy: PlaylistCopy,
    source_is_left: bool,
    issues: Sequence[Issue],
    *,
    duplicates: tuple[DuplicateOccurrence, ...] = (),
    audio_guards: tuple[AudioGuard, ...] = (),
) -> FrozenPairPlan:
    evidence = source_copy.evidence
    return FrozenPairPlan(
        pair_id=frozen.pair_id,
        mode=frozen.mode,
        leader_device_id=frozen.leader_device_id,
        left=evidence if source_is_left else None,
        right=None if source_is_left else evidence,
        left_duplicates=frozen.left_duplicates,
        right_duplicates=frozen.right_duplicates,
        audio_guards=audio_guards,
        issues=tuple(sorted(issues, key=_issue_sort_key)),
        duplicates=duplicates,
    )


def _header_keys(entry: DeviceEntry, headers: Sequence[object]) -> frozenset[tuple[str, str]]:
    keys: set[tuple[str, str]] = set()
    if entry.device is None:
        return frozenset()
    for header in headers:
        raw = getattr(header, "raw_path", None)
        if not isinstance(raw, str):
            continue
        try:
            resolved = normalize_playlist_location(
                entry.device,
                DeviceLocation(device_id=entry.device_id, raw_path=raw),
            )
        except DomainError:
            continue
        keys.add((resolved.device_id.value, location_keys(resolved).path_key))
    return frozenset(keys)


def _created_pair_id(
    left_entry: DeviceEntry,
    left_path: str,
    right_entry: DeviceEntry,
    right_path: str | None,
) -> str:
    left_key = (
        ""
        if not left_path
        else location_keys(DeviceLocation(device_id=left_entry.device_id, raw_path=left_path)).path_key
    )
    right_key = (
        ""
        if not right_path
        else location_keys(DeviceLocation(device_id=right_entry.device_id, raw_path=right_path)).path_key
    )
    payload = sorted(
        [
            [left_entry.device_id.value, left_key],
            [right_entry.device_id.value, right_key],
        ]
    )
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return "created-" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()
