"""Immutable artifacts for direct and Omni deletion plans.

The artifact is the sealed, serializable identity of one deletion plan. Mutable
execution state lives only in SQL; everything here is frozen and validated.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, TypedDict

from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.tracks.models import TrackId

DeletionMode = Literal["omni_track", "track_device", "playlist_device"]
DeletionStepKind = Literal["rewrite_m3u8", "unlink", "delete_catalog"]
DeletionState = Literal["pending", "running", "done", "failed", "uncertain"]
DeletionObservation = Literal["absent", "original", "output", "divergent", "unknown"]

DELETION_WARNINGS = frozenset(
    {
        "catalog_only",
        "auto_purge_on_delete_deprecated",
        "m3u8_purge_disabled",
        "unsupported_lines_preserved",
        "playlist_scope_incomplete",
        "unmanaged_locations_kept",
        "catalog_unchanged",
        "pair_unchanged",
        "matching_sha256_unavailable",
        "matching_sha256_mismatch",
    }
)

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX32 = re.compile(r"^[0-9a-f]{32}$")


class DeletionStepState(StrEnum):
    """Durable state of one deletion step."""

    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True, slots=True)
class DeletionTarget:
    """One physical file with its sealed precondition and optional full digest."""

    location: DeviceLocation
    expected: FilePrecondition | None
    sha256: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.location, DeviceLocation):
            raise ValueError("deletion target requires a device location")
        if self.expected is not None and not isinstance(self.expected, FilePrecondition):
            raise ValueError("deletion target expected facts must be a FilePrecondition or None")
        if self.sha256 is not None:
            if self.expected is None:
                raise ValueError("a deletion target digest requires sealed file facts")
            if not isinstance(self.sha256, str) or _HEX64.fullmatch(self.sha256) is None:
                raise ValueError("deletion target digest must be lowercase SHA-256")

    @property
    def path_key(self) -> str:
        return location_keys(self.location).path_key


@dataclass(frozen=True, slots=True)
class PlaylistGuard:
    """One observed M3U8 copy and its optional byte-preserving output."""

    original: DeletionTarget
    output: bytes | None
    removed_lines: tuple[int, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "removed_lines", tuple(self.removed_lines))
        if not isinstance(self.original, DeletionTarget):
            raise ValueError("playlist guard requires an original target")
        if self.original.expected is None or self.original.sha256 is None:
            raise ValueError("playlist guard requires sealed facts and a full digest")
        if self.output is not None and not isinstance(self.output, bytes):
            raise ValueError("playlist guard output must be bytes or None")
        if self.output is not None and not self.output:
            raise ValueError("playlist guard output must not be empty")
        for line in self.removed_lines:
            if type(line) is not int or line < 1:
                raise ValueError("removed playlist line numbers must be positive integers")
        if len(self.removed_lines) != len(set(self.removed_lines)):
            raise ValueError("removed playlist line numbers must be unique")
        if (self.output is None) != (not self.removed_lines):
            raise ValueError("playlist output and removed lines must be present together")


@dataclass(frozen=True, slots=True)
class DeletionArtifact:
    """Sealed plan identity and all physical targets of one deletion operation."""

    plan_id: str
    mode: DeletionMode
    selected_id: str
    device_fingerprint: str
    matching_fingerprint: str | None
    deletion_fingerprint: str
    matches: tuple[tuple[str, str], ...]
    owners: tuple[tuple[TrackId, tuple[DeviceLocation, ...]], ...]
    unlinks: tuple[DeletionTarget, ...]
    playlists: tuple[PlaylistGuard, ...]
    warnings: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "matches", tuple(sorted(tuple(item) for item in self.matches)))
        object.__setattr__(
            self,
            "owners",
            tuple(
                (
                    track_id,
                    tuple(sorted(locations, key=lambda item: (item.device_id.value, location_keys(item).path_key))),
                )
                for track_id, locations in sorted(self.owners, key=lambda item: item[0].value)
            ),
        )
        object.__setattr__(self, "unlinks", tuple(self.unlinks))
        object.__setattr__(self, "playlists", tuple(self.playlists))
        object.__setattr__(self, "warnings", tuple(sorted(set(self.warnings))))
        self._validate_identity()
        self._validate_content()
        object.__setattr__(
            self,
            "unlinks",
            tuple(
                sorted(
                    self.unlinks,
                    key=lambda item: (item.location.device_id.value, item.path_key),
                )
            ),
        )
        object.__setattr__(
            self,
            "playlists",
            tuple(
                sorted(
                    self.playlists,
                    key=lambda item: (item.original.location.device_id.value, item.original.path_key),
                )
            ),
        )

    def _validate_identity(self) -> None:
        if not isinstance(self.plan_id, str) or _HEX32.fullmatch(self.plan_id) is None:
            raise ValueError("deletion plan id must be 32 lowercase hex characters")
        if self.mode not in ("omni_track", "track_device", "playlist_device"):
            raise ValueError("invalid deletion mode")
        if not isinstance(self.selected_id, str) or not self.selected_id.strip():
            raise ValueError("deletion selected id must be non-empty")
        for name, value in (
            ("device_fingerprint", self.device_fingerprint),
            ("deletion_fingerprint", self.deletion_fingerprint),
        ):
            if not isinstance(value, str) or _HEX64.fullmatch(value) is None:
                raise ValueError(f"deletion {name} must be lowercase SHA-256")
        if self.matching_fingerprint is not None and (
            not isinstance(self.matching_fingerprint, str) or _HEX64.fullmatch(self.matching_fingerprint) is None
        ):
            raise ValueError("deletion matching fingerprint must be lowercase SHA-256 or None")
        if self.mode != "omni_track" and self.matching_fingerprint is not None:
            raise ValueError("matching fingerprint is only valid for OmniDelete")

    def _validate_content(self) -> None:
        if len(self.matches) != len(set(self.matches)):
            raise ValueError("deletion matches must be unique")
        for pair in self.matches:
            if len(pair) != 2 or any(not isinstance(item, str) or not item for item in pair):
                raise ValueError("deletion matches must be pairs of non-empty ids")
        seen_owners: set[TrackId] = set()
        for track_id, locations in self.owners:
            if not isinstance(track_id, TrackId):
                raise ValueError("deletion owners must use TrackId values")
            if track_id in seen_owners:
                raise ValueError("deletion owners must be unique")
            seen_owners.add(track_id)
            if len(locations) != len(set(locations)):
                raise ValueError("deletion owner locations must be unique")
            if any(not isinstance(location, DeviceLocation) for location in locations):
                raise ValueError("deletion owner locations must be DeviceLocation values")
        if any(not isinstance(target, DeletionTarget) for target in self.unlinks):
            raise ValueError("deletion unlinks must be DeletionTarget values")
        unlink_keys = [(target.location.device_id.value, target.path_key) for target in self.unlinks]
        if len(unlink_keys) != len(set(unlink_keys)):
            raise ValueError("deletion unlink targets must be unique")
        if any(not isinstance(guard, PlaylistGuard) for guard in self.playlists):
            raise ValueError("deletion playlists must be PlaylistGuard values")
        playlist_keys = [(guard.original.location.device_id.value, guard.original.path_key) for guard in self.playlists]
        if len(playlist_keys) != len(set(playlist_keys)):
            raise ValueError("deletion playlist guards must be unique")
        if any(not isinstance(guard, PlaylistGuard) for guard in self.playlists):
            raise ValueError("deletion playlists must be PlaylistGuard values")
        if not set(self.warnings) <= DELETION_WARNINGS:
            raise ValueError("deletion warnings must belong to the closed set")
        if tuple(sorted(set(self.warnings))) != self.warnings:
            raise ValueError("deletion warnings must be a sorted unique tuple")
        owner_locations = {location for _track_id, locations in self.owners for location in locations}
        if self.mode == "playlist_device":
            if self.matches or self.owners or self.playlists:
                raise ValueError("playlist device deletion has no catalog or playlist guard evidence")
            if len(self.unlinks) != 1:
                raise ValueError("playlist device deletion requires exactly one file target")
        elif self.mode == "track_device":
            if len(self.unlinks) != 1:
                raise ValueError("track device deletion requires exactly one file target")
            if len(self.owners) != 1:
                raise ValueError("track device deletion requires exactly one owner")
            if self.unlinks[0].location not in owner_locations:
                raise ValueError("track device target must be one of the owner's locations")
        else:
            if not self.owners:
                raise ValueError("OmniDelete requires at least the selected owner")
            if any(target.location not in owner_locations for target in self.unlinks):
                raise ValueError("OmniDelete unlinks must belong to sealed owners")
            if self.selected_id not in {track_id.value for track_id, _locations in self.owners}:
                raise ValueError("OmniDelete owners must include the selected track")

    @property
    def track_ids(self) -> tuple[str, ...]:
        return tuple(sorted(track_id.value for track_id, _locations in self.owners))

    def steps(self) -> tuple[DeletionStep, ...]:
        """Ordered executable steps; guarded rewrites precede unlinks and the DB step."""
        result: list[DeletionStep] = []
        for guard in self.playlists:
            if guard.output is not None:
                result.append(
                    DeletionStep(
                        index=len(result),
                        kind="rewrite_m3u8",
                        device_id=guard.original.location.device_id.value,
                        path=guard.original.location.raw_path,
                        removed_lines=guard.removed_lines,
                    )
                )
        for target in self.unlinks:
            result.append(
                DeletionStep(
                    index=len(result),
                    kind="unlink",
                    device_id=target.location.device_id.value,
                    path=target.location.raw_path,
                    removed_lines=(),
                )
            )
        if self.mode == "omni_track":
            result.append(
                DeletionStep(
                    index=len(result),
                    kind="delete_catalog",
                    device_id=None,
                    path=None,
                    removed_lines=(),
                )
            )
        return tuple(result)


@dataclass(frozen=True, slots=True)
class DeletionStep:
    """One derived executable step of an artifact."""

    index: int
    kind: DeletionStepKind
    device_id: str | None
    path: str | None
    removed_lines: tuple[int, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "removed_lines", tuple(self.removed_lines))


@dataclass(frozen=True, slots=True)
class DeletionStepRecord:
    """Durable state of one deletion step."""

    step_index: int
    state: DeletionStepState
    code: str | None = None


class DeletionStepView(TypedDict):
    index: int
    kind: DeletionStepKind
    device_id: str | None
    path: str | None
    removed_lines: list[int]
    state: DeletionState
    code: str | None
    observation: DeletionObservation | None


class DeletionResult(TypedDict):
    plan_id: str
    mode: DeletionMode
    selected_id: str
    track_ids: list[str]
    matches: list[tuple[str, str]]
    warnings: list[str]
    steps: list[DeletionStepView]
    complete: bool


class DeleteDbResult(TypedDict):
    kind: Literal["track", "playlist"]
    id: str
    removed: bool


def owner_locations(artifact: DeletionArtifact) -> tuple[DeviceLocation, ...]:
    return tuple(location for _track_id, locations in artifact.owners for location in locations)


def locations_by_device(artifact: DeletionArtifact) -> dict[DeviceId, tuple[DeviceLocation, ...]]:
    grouped: dict[DeviceId, list[DeviceLocation]] = {}
    for location in owner_locations(artifact):
        grouped.setdefault(location.device_id, []).append(location)
    return {device_id: tuple(items) for device_id, items in grouped.items()}


def sorted_locations(locations: Iterable[DeviceLocation]) -> tuple[DeviceLocation, ...]:
    return tuple(sorted(locations, key=lambda item: (item.device_id.value, location_keys(item).path_key)))


__all__ = [
    "DELETION_WARNINGS",
    "DeleteDbResult",
    "DeletionArtifact",
    "DeletionMode",
    "DeletionObservation",
    "DeletionResult",
    "DeletionState",
    "DeletionStep",
    "DeletionStepKind",
    "DeletionStepRecord",
    "DeletionStepState",
    "DeletionStepView",
    "DeletionTarget",
    "PlaylistGuard",
    "locations_by_device",
    "owner_locations",
    "sorted_locations",
]
