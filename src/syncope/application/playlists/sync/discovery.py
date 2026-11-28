"""Pure automatic playlist pair discovery.

Names are normalized with NFKC, casefolding and punctuation folding; similarity
is Levenshtein-based and expressed in integer basis points. Content similarity
is Jaccard over known logical file identities and requires at least two shared
identities with complete resolution on both sides. Nothing here reads YAML, a
database or a device; every candidate side and reservation is passed in.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from syncope.application.errors import ApplicationError
from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.playlists.models import PlaylistId

MAX_HEADERS_PER_SIDE = 2_000
MAX_PAIR_COMPARISONS = 1_000_000
MAX_VERIFIED_READ_BYTES = 64 * 1024 * 1024
FUZZY_THRESHOLD_BPS = 8_500
SAVE_MARGIN_BPS = 500
SHORT_NAME_LIMIT = 5

type ProposalStatus = Literal["eligible", "ambiguous", "unverified"]
type MatchKind = Literal["name", "content"]

_NON_ALNUM = re.compile(r"[\W_]+")


class DiscoveryError(ApplicationError):
    """Root error of playlist pair discovery."""


class DiscoveryLimitError(DiscoveryError):
    """A discovery cap would be exceeded; no truncated result may be saved."""


class InvalidDiscoveryInputError(DiscoveryError):
    """A candidate header or reservation is structurally invalid."""


class DiscoveryReportInvalidError(DiscoveryError):
    """A stored or encoded discovery report is malformed or noncanonical."""


def normalize_playlist_name(name: str) -> str:
    """Normalize a display name for fuzzy comparison."""
    if not isinstance(name, str):
        raise InvalidDiscoveryInputError("playlist name must be a string")
    folded = unicodedata.normalize("NFKC", name).casefold()
    return _NON_ALNUM.sub(" ", folded).strip()


def _levenshtein(left: str, right: str) -> int:
    if left == right:
        return 0
    if not left:
        return len(right)
    if not right:
        return len(left)
    previous = list(range(len(right) + 1))
    for left_index, left_char in enumerate(left, start=1):
        current = [left_index]
        for right_index, right_char in enumerate(right, start=1):
            insert = current[right_index - 1] + 1
            delete = previous[right_index] + 1
            replace = previous[right_index - 1] + (left_char != right_char)
            current.append(min(insert, delete, replace))
        previous = current
    return previous[-1]


def name_score_bps(left: str, right: str) -> int:
    """Score two display names in integer basis points (0вЂ¦10 000)."""
    left_name = normalize_playlist_name(left)
    right_name = normalize_playlist_name(right)
    if not left_name or not right_name:
        return 0
    if left_name != right_name and (len(left_name) < SHORT_NAME_LIMIT or len(right_name) < SHORT_NAME_LIMIT):
        return 0
    longest = max(len(left_name), len(right_name))
    distance = _levenshtein(left_name, right_name)
    return ((longest - distance) * 10_000) // longest


def content_score_bps(
    left: frozenset[str],
    right: frozenset[str],
    *,
    left_complete: bool,
    right_complete: bool,
) -> int:
    """Score two playlists by set Jaccard over known logical identities."""
    if not left_complete or not right_complete or not left or not right:
        return 0
    shared = len(left & right)
    if shared < 2:
        return 0
    union = len(left | right)
    if union == 0:
        return 0
    score = (shared * 10_000) // union
    return score if score >= FUZZY_THRESHOLD_BPS else 0


@dataclass(frozen=True, slots=True)
class PlaylistCandidate:
    """One catalog playlist header with optional read-only content evidence."""

    device_id: DeviceId
    location: DeviceLocation
    name: str
    playlist_id: PlaylistId | None = None
    identities: frozenset[str] = frozenset()
    complete: bool = False
    reserved: bool = False
    verified: bool = True

    def __post_init__(self) -> None:
        if type(self.device_id) is not DeviceId:
            raise InvalidDiscoveryInputError("candidate device must be a DeviceId")
        if type(self.location) is not DeviceLocation:
            raise InvalidDiscoveryInputError("candidate location must be a DeviceLocation")
        if self.location.device_id != self.device_id:
            raise InvalidDiscoveryInputError("candidate location belongs to another device")
        if not isinstance(self.name, str) or not self.name.strip():
            raise InvalidDiscoveryInputError("candidate name must be a non-empty string")
        if self.playlist_id is not None and type(self.playlist_id) is not PlaylistId:
            raise InvalidDiscoveryInputError("candidate playlist id must be a PlaylistId or None")
        identities = frozenset(self.identities)
        if any(not isinstance(identity, str) or not identity for identity in identities):
            raise InvalidDiscoveryInputError("candidate identities must be non-empty strings")
        object.__setattr__(self, "identities", identities)
        for name, value in (
            ("complete", self.complete),
            ("reserved", self.reserved),
            ("verified", self.verified),
        ):
            if type(value) is not bool:
                raise InvalidDiscoveryInputError(f"candidate {name} flag must be a boolean")

    @property
    def physical_key(self) -> tuple[str, str]:
        return (self.device_id.value, location_keys(self.location).path_key)


@dataclass(frozen=True, slots=True)
class PlaylistPairProposal:
    """One scored candidate pair with its deterministic identity and status."""

    pair_id: str
    left: PlaylistCandidate
    right: PlaylistCandidate
    score_bps: int
    matched_by: MatchKind
    status: ProposalStatus

    def __post_init__(self) -> None:
        if not isinstance(self.pair_id, str) or not self.pair_id.startswith("auto-"):
            raise InvalidDiscoveryInputError("proposal id must be an auto pair id")
        if type(self.left) is not PlaylistCandidate or type(self.right) is not PlaylistCandidate:
            raise InvalidDiscoveryInputError("proposal sides must be playlist candidates")
        if type(self.score_bps) is not int or not 0 <= self.score_bps <= 10_000:
            raise InvalidDiscoveryInputError("proposal score must be integer basis points")
        if self.matched_by not in ("name", "content"):
            raise InvalidDiscoveryInputError("proposal match kind is unknown")
        if self.status not in ("eligible", "ambiguous", "unverified"):
            raise InvalidDiscoveryInputError("proposal status is unknown")


@dataclass(frozen=True, slots=True)
class DiscoveryReport:
    """One discovery run's proposals and saved-row count."""

    proposals: tuple[PlaylistPairProposal, ...]
    saved_count: int
    complete: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "proposals", tuple(self.proposals))
        if type(self.saved_count) is not int or self.saved_count < 0:
            raise ValueError("saved_count must be a non-negative integer")
        if type(self.complete) is not bool:
            raise ValueError("complete must be a boolean")


def discovery_pair_id(left: PlaylistCandidate, right: PlaylistCandidate) -> str:
    """Build the deterministic automatic pair id from both physical sides."""
    payload = sorted([list(left.physical_key), list(right.physical_key)])
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return "auto-" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _validate_side(candidates: Sequence[PlaylistCandidate], name: str) -> tuple[PlaylistCandidate, ...]:
    items = tuple(candidates)
    for candidate in items:
        if type(candidate) is not PlaylistCandidate:
            raise InvalidDiscoveryInputError(f"{name} candidates must be PlaylistCandidate instances")
    devices = {candidate.device_id for candidate in items}
    if len(devices) > 1:
        raise InvalidDiscoveryInputError(f"{name} candidates must belong to one device")
    keys: set[tuple[str, str]] = set()
    for candidate in items:
        if candidate.physical_key in keys:
            raise InvalidDiscoveryInputError(f"{name} candidates must have distinct physical paths")
        keys.add(candidate.physical_key)
    return items


def _top_info(values: Sequence[int]) -> tuple[int, int, int]:
    """Return the best score, how many candidates share it and the next best."""
    ordered = sorted(values, reverse=True)
    best = ordered[0]
    count = ordered.count(best)
    second = ordered[1] if len(ordered) > 1 else -1
    return best, count, second


def score_playlist_pairs(
    left: Sequence[PlaylistCandidate],
    right: Sequence[PlaylistCandidate],
    *,
    max_headers_per_side: int = MAX_HEADERS_PER_SIDE,
    max_comparisons: int = MAX_PAIR_COMPARISONS,
) -> tuple[PlaylistPairProposal, ...]:
    """Score every available candidate pair and mark savable proposals.

    Reserved sides are never proposed. A proposal is eligible only when it is a
    unique mutual top with a 500-bps margin on both sides and both copies are
    verified readable. Ties and small margins stay ambiguous regardless of the
    input order. Output is sorted by descending score and then physical ids.
    """
    if type(max_headers_per_side) is not int or max_headers_per_side <= 0:
        raise InvalidDiscoveryInputError("max_headers_per_side must be a positive integer")
    if type(max_comparisons) is not int or max_comparisons <= 0:
        raise InvalidDiscoveryInputError("max_comparisons must be a positive integer")
    left_items = _validate_side(left, "left")
    right_items = _validate_side(right, "right")
    if len(left_items) > max_headers_per_side or len(right_items) > max_headers_per_side:
        raise DiscoveryLimitError(f"discovery accepts at most {max_headers_per_side} headers per side")
    if left_items and right_items and left_items[0].device_id == right_items[0].device_id:
        raise InvalidDiscoveryInputError("discovery requires two different devices")

    available_left = tuple(candidate for candidate in left_items if not candidate.reserved)
    available_right = tuple(candidate for candidate in right_items if not candidate.reserved)
    if len(available_left) * len(available_right) > max_comparisons:
        raise DiscoveryLimitError(f"discovery would exceed {max_comparisons} pair comparisons")

    scores: dict[tuple[tuple[str, str], tuple[str, str]], int] = {}
    matched_by: dict[tuple[tuple[str, str], tuple[str, str]], MatchKind] = {}
    checked = 0
    for left_candidate in available_left:
        for right_candidate in available_right:
            checked += 1
            if checked > max_comparisons:
                raise DiscoveryLimitError(f"discovery exceeded {max_comparisons} pair comparisons")
            name_score = name_score_bps(left_candidate.name, right_candidate.name)
            content = content_score_bps(
                left_candidate.identities,
                right_candidate.identities,
                left_complete=left_candidate.complete,
                right_complete=right_candidate.complete,
            )
            score = max(name_score, content)
            if score < FUZZY_THRESHOLD_BPS:
                continue
            key = (left_candidate.physical_key, right_candidate.physical_key)
            scores[key] = score
            matched_by[key] = "name" if name_score >= content else "content"

    proposals: list[PlaylistPairProposal] = []
    left_by_key = {candidate.physical_key: candidate for candidate in available_left}
    right_by_key = {candidate.physical_key: candidate for candidate in available_right}
    left_values: dict[tuple[str, str], list[int]] = {}
    right_values: dict[tuple[str, str], list[int]] = {}
    for (left_key, right_key), score in scores.items():
        left_values.setdefault(left_key, []).append(score)
        right_values.setdefault(right_key, []).append(score)
    for key, score in scores.items():
        left_key, right_key = key
        left_best, left_top_count, left_second = _top_info(left_values[left_key])
        right_best, right_top_count, right_second = _top_info(right_values[right_key])
        left_candidate = left_by_key[left_key]
        right_candidate = right_by_key[right_key]
        unverified = not (left_candidate.verified and right_candidate.verified)
        if unverified:
            status: ProposalStatus = "unverified"
        elif left_top_count != 1 or right_top_count != 1 or score != left_best or score != right_best:
            status = "ambiguous"
        else:
            margin_ok = (left_second < 0 or score - left_second >= SAVE_MARGIN_BPS) and (
                right_second < 0 or score - right_second >= SAVE_MARGIN_BPS
            )
            status = "eligible" if margin_ok else "ambiguous"
        proposals.append(
            PlaylistPairProposal(
                pair_id=discovery_pair_id(left_candidate, right_candidate),
                left=left_candidate,
                right=right_candidate,
                score_bps=score,
                matched_by=matched_by[key],
                status=status,
            )
        )

    proposals.sort(
        key=lambda proposal: (
            -proposal.score_bps,
            proposal.left.physical_key,
            proposal.right.physical_key,
        )
    )
    return tuple(proposals)


__all__ = [
    "FUZZY_THRESHOLD_BPS",
    "MAX_HEADERS_PER_SIDE",
    "MAX_PAIR_COMPARISONS",
    "MAX_VERIFIED_READ_BYTES",
    "SAVE_MARGIN_BPS",
    "DiscoveryError",
    "DiscoveryLimitError",
    "DiscoveryReport",
    "DiscoveryReportInvalidError",
    "InvalidDiscoveryInputError",
    "MatchKind",
    "PlaylistCandidate",
    "PlaylistPairProposal",
    "ProposalStatus",
    "content_score_bps",
    "discovery_pair_id",
    "name_score_bps",
    "normalize_playlist_name",
    "score_playlist_pairs",
]
