"""Two-stage deletion planning for full sync (ADR-0033).

The first stage is pure: it turns exact catalog delete previews, the sealing
snapshots and catalog ownership into provisional unlinks, preserved row reasons
and catalog-delete candidates. The second stage seals the purge guards of the
selected managed playlist copies. No file or database mutation happens here.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from syncope.application.deletion.guards import DeletionGuards
from syncope.application.deletion.m3u8 import purge_m3u8
from syncope.application.deletion.models import DeletionTarget, PlaylistGuard
from syncope.application.errors import SyncEvidenceError
from syncope.application.full_sync.errors import FullSyncPlanningError
from syncope.application.full_sync.models import (
    DeletionCandidatePlan,
    FullSyncDeletionPlan,
    FullSyncUnlink,
    FullSyncWarning,
    PlaylistDeletion,
    PreservedReason,
    PreservedTrack,
    WarningSeverity,
    preferred_preserved_reason,
)
from syncope.application.full_sync.ports import FullSyncUoWFactoryProtocol
from syncope.application.playlists.sync.errors import PlaylistPlanInvalidError
from syncope.application.settings.enums import MissingPlaylistsMode, ScopePolicy
from syncope.application.settings.pairs import PlaylistPair, PlaylistPairs
from syncope.application.settings.policies import DeletionPlaylistsPolicy
from syncope.domain.devices.models import Device, DeviceId, DeviceRoot, device_path, owning_root, path_key
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.playlists.paths import normalize_playlist_location, validate_playlist_location
from syncope.domain.snapshots.models import SnapshotResult, SnapshotScopeKind, TrackSnapshot
from syncope.domain.sync.models import (
    FileEvidence,
    FrozenSyncPlan,
    ResolvedSyncScope,
    SyncDeletePreview,
    SyncTopology,
)
from syncope.domain.tracks.models import Track, TrackId
from syncope.exceptions import DomainError


def _seconds(value: datetime) -> int:
    return int(value.astimezone(UTC).timestamp())


def _digest(payload: object) -> str:
    text = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _target_key(devices: Mapping[DeviceId, Device], location: DeviceLocation) -> tuple[str, str]:
    return location.device_id.value, location_keys(location).path_key


def _snapshot_entries(result: SnapshotResult, device: Device) -> dict[str, TrackSnapshot]:
    return {path_key(device.kind, entry.location.raw_path): entry for entry in result.snapshot.entries}


def _covered(result: SnapshotResult, device: Device, location: DeviceLocation) -> bool:
    snapshot = result.snapshot
    if not snapshot.complete or result.issues:
        return False
    path = device_path(device.kind, location.raw_path)
    roots = tuple(device_path(device.kind, raw) for raw in snapshot.scope)
    excluded = tuple(device_path(device.kind, raw) for raw in snapshot.excluded)
    if any(path.is_relative_to(root) for root in excluded):
        return False
    if snapshot.scope_kind is SnapshotScopeKind.LIBRARY:
        return any(path.is_relative_to(root) for root in roots)
    return path in roots


def _proven_absent(
    devices: Mapping[DeviceId, Device],
    snapshots: Mapping[DeviceId, SnapshotResult],
    location: DeviceLocation,
) -> bool:
    device = devices.get(location.device_id)
    result = snapshots.get(location.device_id)
    if device is None or result is None:
        return False
    entries = _snapshot_entries(result, device)
    key = path_key(device.kind, location.raw_path)
    return key not in entries and _covered(result, device, location)


def _selected_roots(
    scope: ResolvedSyncScope, left_id: DeviceId, right_id: DeviceId
) -> dict[DeviceId, tuple[DeviceRoot, ...]]:
    left: list[DeviceRoot] = []
    right: list[DeviceRoot] = []
    for slot in scope.slots:
        left.extend(slot.left_roots)
        right.extend(slot.right_roots)
    return {left_id: tuple(left), right_id: tuple(right)}


def _in_selected_scope(
    device: Device,
    location: DeviceLocation,
    selected: Mapping[DeviceId, tuple[DeviceRoot, ...]],
) -> bool:
    roots = selected.get(location.device_id)
    if roots is None:
        return False
    root = owning_root(device, location.raw_path)
    return root is not None and root in roots


@dataclass(frozen=True, slots=True)
class SelectedPlaylistPairs:
    """Playlist pairs bound to one request: one explicit or the whole scope set."""

    pairs: tuple[PlaylistPair, ...]
    locations: tuple[DeviceLocation, ...]
    pair_keys: frozenset[tuple[str, str]]
    requested_pair_id: str | None
    skipped: tuple[tuple[str, str, str], ...] = ()

    @property
    def pair_id(self) -> str | None:
        return self.requested_pair_id


def select_playlist_pairs(
    pairs: PlaylistPairs,
    devices: Mapping[DeviceId, Device],
    left_id: DeviceId,
    right_id: DeviceId,
    requested_pair_id: str | None,
    *,
    create_missing: bool = False,
) -> SelectedPlaylistPairs:
    """Resolve one explicit pair or every pair linking exactly these devices.

    With `create_missing` an enabled incomplete pair whose refs all belong to
    these two devices is still selected so its absent copy can be created.
    """
    device_values = {left_id.value, right_id.value}
    if create_missing:
        candidates = [pair for pair in pairs.pairs if pair.enabled and pair.refs and set(pair.refs) <= device_values]
    else:
        candidates = [pair for pair in pairs.pairs if pair.enabled and device_values <= set(pair.refs)]
    if requested_pair_id is not None:
        selected = tuple(pair for pair in candidates if pair.id == requested_pair_id)
        if not selected:
            raise FullSyncPlanningError(
                f"unknown or disabled playlist pair: {requested_pair_id!r}",
                code="playlist_pair_invalid",
            )
    else:
        selected = tuple(candidates)
    locations: list[DeviceLocation] = []
    keys: set[tuple[str, str]] = set()
    valid: list[PlaylistPair] = []
    skipped: list[tuple[str, str, str]] = []
    for pair in selected:
        pair_locations: list[DeviceLocation] = []
        pair_failed = False
        for device_value in (left_id.value, right_id.value):
            ref = pair.refs.get(device_value)
            device = devices.get(DeviceId(device_value))
            if ref is None or device is None:
                continue
            try:
                location = DeviceLocation(device_id=DeviceId(device_value), raw_path=ref.path)
                validate_playlist_location(device, location)
                location = normalize_playlist_location(device, location)
            except (DomainError, SyncEvidenceError) as exc:
                if requested_pair_id is not None:
                    raise FullSyncPlanningError(
                        f"playlist pair {pair.id!r} references an unmanaged playlist",
                        code="playlist_pair_invalid",
                    ) from exc
                skipped.append((pair.id, device_value, ref.path))
                pair_failed = True
                break
            pair_locations.append(location)
        if pair_failed:
            continue
        valid.append(pair)
        for location in pair_locations:
            if (location.device_id.value, location_keys(location).path_key) not in keys:
                locations.append(location)
            keys.add((location.device_id.value, location_keys(location).path_key))
    return SelectedPlaylistPairs(
        pairs=tuple(valid),
        locations=tuple(locations),
        pair_keys=frozenset(keys),
        requested_pair_id=requested_pair_id,
        skipped=tuple(skipped),
    )


class FullSyncDeletionPlanner:
    """Build optimistic-free deletion candidates and seal playlist purges."""

    def __init__(self, uow_factory: FullSyncUoWFactoryProtocol) -> None:
        self._uow_factory = uow_factory

    async def candidates(
        self,
        *,
        plan: FrozenSyncPlan,
        devices: Mapping[DeviceId, Device],
        snapshots: Mapping[DeviceId, SnapshotResult],
        selected: SelectedPlaylistPairs,
        scope_policy: ScopePolicy,
        stale_target_tracks: Sequence[Track] = (),
    ) -> DeletionCandidatePlan:
        previews = plan.delete_previews
        if not previews and not stale_target_tracks:
            return DeletionCandidatePlan()
        left_id = plan.left_device_id
        right_id = plan.right_device_id
        selected_roots = _selected_roots(plan.scope, left_id, right_id)
        preview_keys = [_target_key(devices, preview.target.location) for preview in previews]
        async with self._uow_factory() as uow:
            owners = await uow.catalog.lookup_locations([(DeviceId(device), key) for device, key in preview_keys])

        warnings: list[FullSyncWarning] = []
        groups: dict[str, tuple[Track, list[SyncDeletePreview]]] = {}
        for preview, owner_key in zip(previews, preview_keys, strict=True):
            owner = owners.get(owner_key)
            if owner is None:
                warnings.append(
                    FullSyncWarning(
                        code="unmanaged_orphan",
                        severity=WarningSeverity.PARTIAL,
                        message="a deleted file has no catalog owner and is preserved",
                        device_id=preview.target.location.device_id,
                        path=preview.target.location.raw_path,
                    )
                )
                continue
            if plan.topology is not SyncTopology.BIDIRECTIONAL and preview.leader_device_id != plan.leader_device_id:
                raise FullSyncPlanningError(
                    "a delete preview does not belong to the plan leader",
                    code="delete_preview_leader_mismatch",
                )
            existing = groups.get(owner.track_id.value)
            if existing is None:
                groups[owner.track_id.value] = (owner, [preview])
            else:
                existing[1].append(preview)

        unlinks: list[FullSyncUnlink] = []
        preserved: list[PreservedTrack] = []
        suppressed: set[tuple[str, str]] = set()
        last_copy_tracks: list[Track] = []

        for track, track_previews in groups.values():
            known = tuple(track.locations or frozenset())
            in_scope_locations = [
                location
                for location in known
                if location.device_id in devices
                and _in_selected_scope(devices[location.device_id], location, selected_roots)
            ]
            if plan.topology is not SyncTopology.BIDIRECTIONAL:
                outside_scope_known = [location for location in known if location not in in_scope_locations]
                if scope_policy is ScopePolicy.CATALOG_SCOPE and outside_scope_known:
                    continue
                for preview in track_previews:
                    key = _target_key(devices, preview.target.location)
                    if not _present_exactly(devices, snapshots, preview.target):
                        raise FullSyncPlanningError(
                            f"delete preview is no longer backed by the plan snapshot: {preview.target.location.raw_path!r}",
                            code="delete_preview_stale",
                        )
                    unlinks.append(FullSyncUnlink(track_id=track.track_id, target=_deletion_target(preview.target)))
                    suppressed.add(key)

            remaining = [
                location for location in known if all(location != preview.target.location for preview in track_previews)
            ]
            reasons: list[PreservedReason] = []
            if plan.topology is SyncTopology.BIDIRECTIONAL:
                reasons.append(PreservedReason.BIDIRECTIONAL_PREVIEW)
                warnings.append(
                    FullSyncWarning(
                        code="bidirectional_preview_preserved",
                        severity=WarningSeverity.INFO,
                        message="a bidirectional preview never deletes a catalog row",
                        track_id=track.track_id,
                        device_id=track_previews[0].target.location.device_id,
                        path=track_previews[0].target.location.raw_path,
                    )
                )
                preserved.append(
                    PreservedTrack(track_id=track.track_id, reason=preferred_preserved_reason(tuple(reasons)))
                )
                continue
            else:
                outside_pair = [location for location in remaining if location.device_id not in (left_id, right_id)]
                outside_scope = [
                    location
                    for location in remaining
                    if location.device_id in (left_id, right_id) and location not in in_scope_locations
                ]
                local_copy = [
                    location
                    for location in remaining
                    if location.device_id in (left_id, right_id) and location in in_scope_locations
                ]
                if outside_pair:
                    reasons.append(PreservedReason.OUTSIDE_PAIR)
                    warnings.append(
                        FullSyncWarning(
                            code="outside_pair_copy_preserved",
                            severity=WarningSeverity.PARTIAL,
                            message="a known copy outside the selected pair preserves the track row",
                            track_id=track.track_id,
                            device_id=track_previews[0].target.location.device_id,
                            path=track_previews[0].target.location.raw_path,
                        )
                    )
                if outside_scope:
                    reasons.append(PreservedReason.OUTSIDE_SCOPE)
                    warnings.append(
                        FullSyncWarning(
                            code="outside_scope_copy_preserved",
                            severity=WarningSeverity.PARTIAL,
                            message="a known copy outside the selected scope preserves the track row",
                            track_id=track.track_id,
                            device_id=track_previews[0].target.location.device_id,
                            path=track_previews[0].target.location.raw_path,
                        )
                    )
                if local_copy:
                    reasons.append(PreservedReason.REMAINING_COPY)
                if reasons:
                    preserved.append(
                        PreservedTrack(track_id=track.track_id, reason=preferred_preserved_reason(tuple(reasons)))
                    )
                    continue
            last_copy_tracks.append(track)

        grouped_ids = {track.track_id.value for track, _ in groups.values()}
        stale_ids = {track.track_id.value for track in stale_target_tracks} - grouped_ids
        delete_ids = tuple(track.track_id for track in last_copy_tracks)
        outside_refs: frozenset[str] = frozenset()
        inside_refs: frozenset[str] = frozenset()
        if delete_ids:
            async with self._uow_factory() as uow:
                outside_refs = await uow.playlists.track_ids_referenced_outside(
                    delete_ids,
                    excluded_locations=tuple(sorted(selected.pair_keys)),
                )
                inside_refs = await uow.playlists.track_ids_referenced_in(
                    delete_ids,
                    locations=tuple(sorted(selected.pair_keys)),
                )
            for track in last_copy_tracks:
                if track.track_id.value in outside_refs:
                    preserved.append(
                        PreservedTrack(
                            track_id=track.track_id,
                            reason=PreservedReason.OUTSIDE_PLAYLIST_DB_REFS,
                        )
                    )
                    warnings.append(
                        FullSyncWarning(
                            code="outside_playlist_refs_preserved",
                            severity=WarningSeverity.PARTIAL,
                            message="a playlist reference outside the selected pair preserves the track row",
                            track_id=track.track_id,
                        )
                    )
        purge_tracks = tuple(track for track in last_copy_tracks if track.track_id.value not in outside_refs)
        purge_ids = tuple(track.track_id for track in purge_tracks)
        purge_path_keys: set[str] = set()
        for track in purge_tracks:
            locations = track.locations or frozenset()
            purge_path_keys.update(location_keys(location).path_key for location in locations)
            suppressed.update(_target_key(devices, location) for location in locations)
        if purge_ids and inside_refs and not selected.pairs:
            warnings.append(
                FullSyncWarning(
                    code="playlist_references_left",
                    severity=WarningSeverity.PARTIAL,
                    message="no playlist pair is selected; managed playlist references remain",
                )
            )
        # Stale target owners keep their playlist references: the final
        # transaction reassigns those references to the copied source TrackId
        # before deleting the single-location stale row. This is a safe merge,
        # not a destructive last-copy deletion.
        merged_ids = tuple(TrackId(value) for value in sorted(stale_ids))

        warnings.sort(key=_warning_sort_key)
        unlinks.sort(key=lambda item: (_target_key(devices, item.target.location), item.track_id.value))
        preserved.sort(key=lambda item: item.track_id.value)
        return DeletionCandidatePlan(
            unlinks=tuple(unlinks),
            catalog_delete_track_ids=purge_ids,
            preserved_tracks=tuple(preserved),
            warnings=tuple(warnings),
            merged_track_ids=merged_ids,
            playlist_purge_track_ids=purge_ids,
            purge_path_keys=frozenset(purge_path_keys),
            suppressed_path_keys=frozenset(suppressed),
        )

    async def seal(
        self,
        *,
        plan: FrozenSyncPlan,
        candidates: DeletionCandidatePlan,
        devices: Mapping[DeviceId, Device],
        guards: DeletionGuards | None,
        selected: SelectedPlaylistPairs,
        policy: DeletionPlaylistsPolicy,
        scope_policy: ScopePolicy,
        excluded_locations: frozenset[tuple[str, str]] = frozenset(),
        missing_playlists: MissingPlaylistsMode = MissingPlaylistsMode.KEEP,
        playlist_deletes: tuple[PlaylistDeletion, ...] = (),
    ) -> FullSyncDeletionPlan:
        purges: tuple[PlaylistGuard, ...] = ()
        warnings = list(candidates.warnings)
        purge_ids = candidates.playlist_purge_track_ids
        if purge_ids and selected.pairs and policy.purge and policy.unsupported == "block":
            if guards is None:
                raise FullSyncPlanningError(
                    "playlist purge requires acquired transports",
                    code="playlist_purge_blocked",
                )
            targets = candidates.purge_path_keys
            sealed: list[PlaylistGuard] = []
            for location in selected.locations:
                if (location.device_id.value, location_keys(location).path_key) in excluded_locations:
                    continue
                if not await guards.supports_rewrite(location.device_id, location):
                    raise FullSyncPlanningError(
                        f"playlist cannot be safely rewritten: {location.raw_path!r}",
                        code="playlist_purge_blocked",
                    )
                original, data = await guards.read_guard(location.device_id, location)
                device = devices[location.device_id]
                try:
                    output, removed = purge_m3u8(
                        data,
                        device=device,
                        playlist=location,
                        targets=targets,
                        unsupported="block",
                    )
                except (DomainError, ValueError) as exc:
                    raise FullSyncPlanningError(
                        f"playlist purge is unsafe: {location.raw_path!r}",
                        code="playlist_purge_blocked",
                    ) from exc
                if output is not None:
                    sealed.append(PlaylistGuard(original=original, output=output, removed_lines=removed))
            purges = tuple(sorted(sealed, key=lambda guard: _guard_key(guard)))
        elif purge_ids:
            warnings.append(
                FullSyncWarning(
                    code="playlist_references_left",
                    severity=WarningSeverity.PARTIAL,
                    message="playlist purge is disabled; managed playlist references remain",
                )
            )

        fingerprint = deletion_config_fingerprint(
            plan=plan,
            selected=selected,
            policy=policy,
            scope_policy=scope_policy,
            missing_playlists=missing_playlists,
        )
        try:
            return FullSyncDeletionPlan(
                topology=plan.topology,
                scope_policy=scope_policy,
                unlinks=candidates.unlinks,
                playlist_purges=purges,
                catalog_delete_track_ids=candidates.catalog_delete_track_ids,
                preserved_tracks=candidates.preserved_tracks,
                warnings=tuple(warnings),
                merged_track_ids=candidates.merged_track_ids,
                playlist_deletes=tuple(playlist_deletes),
                config_fingerprint=fingerprint,
            )
        except ValueError as exc:
            raise PlaylistPlanInvalidError(str(exc)) from exc


def _present_exactly(
    devices: Mapping[DeviceId, Device],
    snapshots: Mapping[DeviceId, SnapshotResult],
    target: FileEvidence,
) -> bool:
    device = devices.get(target.location.device_id)
    result = snapshots.get(target.location.device_id)
    if device is None or result is None:
        return False
    entry = _snapshot_entries(result, device).get(path_key(device.kind, target.location.raw_path))
    if entry is None:
        return False
    return entry.size == target.size and _seconds(entry.modified_at) == _seconds(target.modified_at)


def _deletion_target(target: FileEvidence) -> DeletionTarget:
    from syncope.domain.devices.scan import FilePrecondition

    return DeletionTarget(
        location=target.location,
        expected=FilePrecondition(size=target.size, modified_at=target.modified_at),
        sha256=target.sha256,
    )


def _warning_sort_key(item: FullSyncWarning) -> tuple[str, str, str, str]:
    return (
        item.code,
        "" if item.device_id is None else item.device_id.value,
        item.path or "",
        "" if item.track_id is None else item.track_id.value,
    )


def _guard_key(guard: PlaylistGuard) -> tuple[str, str]:
    return guard.original.location.device_id.value, location_keys(guard.original.location).path_key


def deletion_config_fingerprint(
    *,
    plan: FrozenSyncPlan,
    selected: SelectedPlaylistPairs,
    policy: DeletionPlaylistsPolicy,
    scope_policy: ScopePolicy,
    missing_playlists: MissingPlaylistsMode = MissingPlaylistsMode.KEEP,
) -> str:
    return _digest(
        {
            "schema_version": 1,
            "topology": plan.topology.value,
            "scope_policy": scope_policy.value,
            "playlist_pair": selected.requested_pair_id,
            "playlist_pair_ids": [pair.id for pair in selected.pairs],
            "playlist_pair_keys": sorted(selected.pair_keys),
            "purge": policy.purge,
            "unsupported": policy.unsupported,
            "missing_playlists": missing_playlists.value,
            "catalog_fingerprint": plan.plan_fingerprint,
        }
    )


__all__ = [
    "FullSyncDeletionPlanner",
    "SelectedPlaylistPairs",
    "deletion_config_fingerprint",
    "select_playlist_pairs",
]
