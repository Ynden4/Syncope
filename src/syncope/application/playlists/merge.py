"""Pure merge and duplicate semantics of the playlist sync slice.

Nothing here performs I/O: evidence, translation, hashing and resolution are
acquired outside and passed in as immutable inputs. Master mode mirrors the
leader's ordered occurrences; peer mode keeps each side's own order and appends
only the entries that exceed the local count of the same translated identity.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from syncope.application.playlists.sync_models import (
    DuplicateEvidence,
    DuplicateMode,
    DuplicateOccurrence,
    InvalidPlaylistSyncPlanError,
    TrackOccurrence,
)

_HEX64 = re.compile(r"[0-9a-f]{64}")


def _require_counter(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        raise InvalidPlaylistSyncPlanError(f"{name} must be a non-negative integer")
    return value


def _require_digest(value: object, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or _HEX64.fullmatch(value) is None:
        raise InvalidPlaylistSyncPlanError(f"{name} must be a lowercase SHA-256 digest or None")
    return value


class MergeTranslationError(InvalidPlaylistSyncPlanError):
    """An appended occurrence has no resolved local translation."""


@dataclass(frozen=True, slots=True)
class DedupeCandidate:
    """One occurrence plus the exact per-file evidence required by dedupe."""

    occurrence: TrackOccurrence
    path_key: str
    size: int
    sha256: str | None

    def __post_init__(self) -> None:
        if type(self.occurrence) is not TrackOccurrence:
            raise InvalidPlaylistSyncPlanError("a dedupe candidate requires a track occurrence")
        if not isinstance(self.path_key, str) or not self.path_key:
            raise InvalidPlaylistSyncPlanError("a dedupe candidate requires a normalized path key")
        _require_counter(self.size, "dedupe candidate size")
        _require_digest(self.sha256, "dedupe candidate digest")


@dataclass(frozen=True, slots=True)
class DedupeResult:
    """The side's proposed sequence and linked duplicate records."""

    occurrences: tuple[TrackOccurrence, ...]
    duplicates: tuple[DuplicateOccurrence, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "occurrences", tuple(self.occurrences))
        object.__setattr__(self, "duplicates", tuple(self.duplicates))
        for occurrence in self.occurrences:
            if type(occurrence) is not TrackOccurrence:
                raise InvalidPlaylistSyncPlanError("dedupe occurrences must be TrackOccurrence instances")
        for duplicate in self.duplicates:
            if type(duplicate) is not DuplicateOccurrence:
                raise InvalidPlaylistSyncPlanError("dedupe records must be DuplicateOccurrence instances")


def _require_occurrence_sequence(sequence: Sequence[TrackOccurrence], name: str) -> tuple[TrackOccurrence, ...]:
    items = tuple(sequence)
    for occurrence in items:
        if type(occurrence) is not TrackOccurrence:
            raise InvalidPlaylistSyncPlanError(f"{name} must contain TrackOccurrence instances")
    lines = [occurrence.line for occurrence in items]
    if len(lines) != len(set(lines)):
        raise InvalidPlaylistSyncPlanError(f"{name} source lines must be unique")
    return items


def _same_device(occurrences: Sequence[TrackOccurrence], name: str) -> str:
    if not occurrences:
        return ""
    device_id = occurrences[0].location.device_id
    if any(occurrence.location.device_id != device_id for occurrence in occurrences):
        raise InvalidPlaylistSyncPlanError(f"{name} occurrences must belong to one device")
    return device_id.value


def merge_master(
    leader: Sequence[TrackOccurrence],
    translation: Mapping[int, TrackOccurrence],
) -> tuple[TrackOccurrence, ...]:
    """Return the follower's proposed sequence mirrored from the leader.

    Every leader occurrence, including repetitions, must have one resolved local
    follower occurrence keyed by the leader's source line.
    """
    items = _require_occurrence_sequence(leader, "leader")
    _same_device(items, "leader")
    translated: list[TrackOccurrence] = []
    for occurrence in items:
        target = translation.get(occurrence.line)
        if type(target) is not TrackOccurrence:
            raise MergeTranslationError(f"leader line {occurrence.line} has no resolved follower occurrence")
        translated.append(target)
    _same_device(translated, "follower")
    return tuple(translated)


def _counts(identities: Sequence[str]) -> Counter[str]:
    return Counter(identities)


def _validate_identities(identities: Sequence[str], occurrences: Sequence[TrackOccurrence], name: str) -> tuple[str, ...]:
    items = tuple(identities)
    if len(items) != len(occurrences):
        raise InvalidPlaylistSyncPlanError(f"{name} identities must align with occurrences")
    for identity in items:
        if not isinstance(identity, str) or not identity:
            raise InvalidPlaylistSyncPlanError(f"{name} identity must be a non-empty string")
    return items


def merge_peer(
    left: Sequence[TrackOccurrence],
    right: Sequence[TrackOccurrence],
    *,
    left_identities: Sequence[str],
    right_identities: Sequence[str],
    left_translation: Mapping[int, TrackOccurrence],
    right_translation: Mapping[int, TrackOccurrence],
) -> tuple[tuple[TrackOccurrence, ...], tuple[TrackOccurrence, ...]]:
    """Keep each side's order and append only the opposite side's extra occurrences.

    `left_translation` maps a right source line to its local left occurrence and
    `right_translation` maps a left source line to its local right occurrence.
    Deletions are never propagated: a key present only on one side is added to
    the other side, not removed from its owner.
    """
    left_items = _require_occurrence_sequence(left, "left")
    right_items = _require_occurrence_sequence(right, "right")
    left_ids = _validate_identities(left_identities, left_items, "left")
    right_ids = _validate_identities(right_identities, right_items, "right")
    left_device = _same_device(left_items, "left")
    right_device = _same_device(right_items, "right")
    if left_device and right_device and left_device == right_device:
        raise InvalidPlaylistSyncPlanError("peer sides must belong to different devices")

    left_counts = _counts(left_ids)
    right_counts = _counts(right_ids)

    merged_left = list(left_items)
    seen_right: Counter[str] = Counter()
    for occurrence, identity in zip(right_items, right_ids, strict=True):
        seen_right[identity] += 1
        if seen_right[identity] <= left_counts.get(identity, 0):
            continue
        target = left_translation.get(occurrence.line)
        if type(target) is not TrackOccurrence:
            raise MergeTranslationError(f"right line {occurrence.line} has no resolved left occurrence")
        merged_left.append(target)

    merged_right = list(right_items)
    seen_left: Counter[str] = Counter()
    for occurrence, identity in zip(left_items, left_ids, strict=True):
        seen_left[identity] += 1
        if seen_left[identity] <= right_counts.get(identity, 0):
            continue
        target = right_translation.get(occurrence.line)
        if type(target) is not TrackOccurrence:
            raise MergeTranslationError(f"left line {occurrence.line} has no resolved right occurrence")
        merged_right.append(target)

    _same_device(merged_left, "merged left")
    _same_device(merged_right, "merged right")
    return tuple(merged_left), tuple(merged_right)


def _find(parent: list[int], index: int) -> int:
    while parent[index] != index:
        parent[index] = parent[parent[index]]
        index = parent[index]
    return index


def _union(parent: list[int], left: int, right: int) -> None:
    left_root = _find(parent, left)
    right_root = _find(parent, right)
    if left_root == right_root:
        return
    if left_root < right_root:
        parent[right_root] = left_root
    else:
        parent[left_root] = right_root


def dedupe_occurrences(candidates: Sequence[DedupeCandidate], *, mode: DuplicateMode) -> DedupeResult:
    """Apply the effective duplicate mode to one side's proposed sequence.

    Same normalized physical path always links occurrences. Different paths link
    only when their size and full digest are both equal and present; absent
    digests never prove equality. `off` performs no grouping at all, `report`
    keeps every occurrence and `remove` keeps the first occurrence of each union.
    """
    items = tuple(candidates)
    if mode not in ("off", "report", "remove"):
        raise InvalidPlaylistSyncPlanError("unknown duplicate mode")
    if mode == "off":
        return DedupeResult(occurrences=tuple(item.occurrence for item in items), duplicates=())
    for candidate in items:
        if type(candidate) is not DedupeCandidate:
            raise InvalidPlaylistSyncPlanError("dedupe candidates must be DedupeCandidate instances")

    parent = list(range(len(items)))
    first_by_path: dict[str, int] = {}
    first_by_digest: dict[tuple[int, str], int] = {}
    for index, candidate in enumerate(items):
        previous_path = first_by_path.setdefault(candidate.path_key, index)
        if previous_path != index:
            _union(parent, previous_path, index)
        if candidate.sha256 is not None:
            digest_key = (candidate.size, candidate.sha256)
            previous_digest = first_by_digest.setdefault(digest_key, index)
            if previous_digest != index:
                _union(parent, previous_digest, index)

    kept_by_root: dict[int, int] = {}
    duplicates: list[DuplicateOccurrence] = []
    for index, candidate in enumerate(items):
        root = _find(parent, index)
        kept = kept_by_root.setdefault(root, index)
        if kept == index:
            continue
        evidence: DuplicateEvidence = (
            "same_path" if items[kept].path_key == candidate.path_key else "full_sha256"
        )
        duplicates.append(
            DuplicateOccurrence(
                kept_position=kept,
                duplicate_position=index,
                evidence=evidence,
                removed=mode == "remove",
            )
        )

    if mode == "remove":
        removed_positions = {duplicate.duplicate_position for duplicate in duplicates}
        kept_occurrences = tuple(
            candidate.occurrence for index, candidate in enumerate(items) if index not in removed_positions
        )
    else:
        kept_occurrences = tuple(candidate.occurrence for candidate in items)
    return DedupeResult(occurrences=kept_occurrences, duplicates=tuple(duplicates))


__all__ = [
    "DedupeCandidate",
    "DedupeResult",
    "MergeTranslationError",
    "dedupe_occurrences",
    "merge_master",
    "merge_peer",
]
