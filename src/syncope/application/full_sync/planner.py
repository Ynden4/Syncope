"""Two-stage full-sync planning (ADR-0033).

Stage one runs the catalog planner once and keeps its exact snapshots. Stage
two derives deletion candidates from those snapshots and plans playlists with
future-copy projections and suppressed cleanup lines. Nothing is mutated.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from syncope.application.deletion.guards import DeletionGuards
from syncope.application.deletion.models import DeletionTarget
from syncope.application.devices.ports import DeviceTransportProviderProtocol, TransportLeaseProtocol
from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.tasks import SyncTaskProgress
from syncope.application.errors import InvalidRequestError
from syncope.application.full_sync.deletion_planner import (
    FullSyncDeletionPlanner,
    SelectedPlaylistPairs,
    select_playlist_pairs,
)
from syncope.application.full_sync.errors import FullSyncPlanningError
from syncope.application.full_sync.models import (
    DeletionCandidatePlan,
    FullSyncDeletionPlan,
    FullSyncPlan,
    FullSyncWarning,
    PlaylistDeletion,
    WarningSeverity,
    full_sync_config_fingerprint,
)
from syncope.application.full_sync.ports import (
    CatalogPlanningPort,
    FullSyncUoWFactoryProtocol,
    PlaylistPlanningPort,
)
from syncope.application.playlists.sync.missing import MissingScopeSpec
from syncope.application.playlists.sync.models import (
    CopyProjection,
    FrozenPairPlan,
    FrozenPlaylistPlan,
    ProjectedCopy,
)
from syncope.application.playlists.sync.planner import PlaylistSyncPreparation
from syncope.application.settings.enums import MissingPlaylistsMode, PlaylistPairSource, ScopePolicy
from syncope.application.settings.pairs import PlaylistPair, PlaylistPairs, playlist_pair_digest
from syncope.application.settings.policies import FullSyncSettings
from syncope.domain.devices.models import Device, DeviceId
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.sync.models import FrozenSyncPlan, SyncActionKind
from syncope.domain.tracks.models import Track
from syncope.exceptions import DomainError

if TYPE_CHECKING:
    from syncope.application.playlists.ports import PlaylistReaderFactory
    from syncope.application.playlists.sync.writer import PublisherFactory


class FullSyncPlanner:
    """Compose a sealed catalog, playlist and deletion plan without mutation."""

    def __init__(
        self,
        catalog: CatalogPlanningPort,
        playlist: PlaylistPlanningPort,
        deletion: FullSyncDeletionPlanner,
        uow_factory: FullSyncUoWFactoryProtocol,
        settings: FullSyncSettings,
        playlist_pairs: PlaylistPairs,
        *,
        provider: DeviceTransportProviderProtocol | None = None,
        reader_factory: PlaylistReaderFactory | None = None,
        publisher_factory: PublisherFactory | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._catalog = catalog
        self._playlist = playlist
        self._deletion = deletion
        self._uow_factory = uow_factory
        self._settings = settings
        self._playlist_pairs = playlist_pairs
        self._provider = provider
        self._reader_factory = reader_factory
        self._publisher_factory = publisher_factory
        self._clock = clock

    async def plan(
        self,
        *,
        plan_id: str,
        left: DeviceEntry,
        right: DeviceEntry,
        slot: str | None,
        pair_id: str | None,
        playlist_pair_id: str | None,
        scope_policy: ScopePolicy,
        on_progress: Callable[[SyncTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> FullSyncPlan:
        left_device = _device(left)
        right_device = _device(right)
        context = await self._catalog.prepare(
            left,
            right,
            slot=slot,
            pair_id=pair_id,
            plan_id=plan_id,
        )
        evidence = await self._catalog.plan_with_evidence(
            context,
            left,
            right,
            on_progress=on_progress,
            is_stopping=is_stopping,
        )
        catalog_plan = evidence.outcome.plan
        if catalog_plan.blockers:
            raise FullSyncPlanningError(
                "the catalog plan is blocked or incomplete",
                code="catalog_plan_blocked",
            )
        if catalog_plan.conflicts:
            raise FullSyncPlanningError(
                "the catalog plan has unresolved conflicts",
                code="catalog_plan_conflicts",
            )
        if catalog_plan.delete_actions:
            raise FullSyncPlanningError(
                "full sync never promotes catalog DELETE actions",
                code="catalog_delete_actions_forbidden",
            )
        devices: Mapping[DeviceId, Device] = {
            left_device.device_id: left_device,
            right_device.device_id: right_device,
        }
        selected = select_playlist_pairs(
            self._playlist_pairs,
            devices,
            left_device.device_id,
            right_device.device_id,
            playlist_pair_id,
            create_missing=self._settings.playlists_create_missing,
        )
        stale_targets = await self._stale_target_tracks(catalog_plan, devices)
        candidates = await self._deletion.candidates(
            plan=catalog_plan,
            devices=devices,
            snapshots={
                left_device.device_id: evidence.left_snapshot,
                right_device.device_id: evidence.right_snapshot,
            },
            selected=selected,
            scope_policy=scope_policy,
            stale_target_tracks=stale_targets,
        )
        projection = await self._projection(
            catalog_plan,
            devices,
            stale_ids=frozenset(track.track_id.value for track in stale_targets),
        )
        preparation = await self._playlist.prepare(
            left_device.device_id,
            right_device.device_id,
            selected.pair_id,
            pair_ids=(None if selected.requested_pair_id is not None else tuple(pair.id for pair in selected.pairs)),
            missing_entries_mode=self._settings.missing_entries,
        )
        playlist_plan = await self._playlist.plan(
            preparation,
            projection=projection,
            suppressed_path_keys=candidates.suppressed_path_keys,
            schema_version=3,
            missing_scope=tuple(
                MissingScopeSpec(slot=item.slot, left_roots=item.left_roots, right_roots=item.right_roots)
                for item in catalog_plan.scope.slots
            ),
            allow_missing_playlists=True,
        )
        playlist_plan, playlist_deletes = self._missing_master_playlists(
            playlist_plan,
            preparation,
            left_device.device_id,
            right_device.device_id,
        )
        if any(pair.blocking for pair in playlist_plan.pairs):
            raise FullSyncPlanningError(
                "the playlist pair plan has blocking issues",
                code="playlist_plan_blocked",
            )
        deletion_plan = await self._seal_deletion(
            catalog_plan=catalog_plan,
            candidates=candidates,
            devices=devices,
            left=left,
            right=right,
            selected=selected,
            scope_policy=scope_policy,
            playlist_plan=playlist_plan,
            playlist_deletes=playlist_deletes,
        )
        if selected.skipped:
            deletion_plan = replace(
                deletion_plan,
                warnings=deletion_plan.warnings
                + tuple(
                    FullSyncWarning(
                        code="playlist_pair_skipped",
                        severity=WarningSeverity.INFO,
                        message=(f"playlist pair {pair_id!r} was skipped: {path!r} is outside managed playlist roots"),
                        device_id=DeviceId(device_value),
                        path=path,
                    )
                    for pair_id, device_value, path in selected.skipped
                ),
            )
        missing_warnings = _missing_entry_warnings(playlist_plan)
        if missing_warnings:
            deletion_plan = replace(
                deletion_plan,
                warnings=tuple(
                    sorted(
                        (*deletion_plan.warnings, *missing_warnings),
                        key=lambda item: (
                            item.code,
                            "" if item.device_id is None else item.device_id.value,
                            item.path or "",
                        ),
                    )
                ),
            )
        created_at = self._clock()
        if created_at.utcoffset() is None:
            raise InvalidRequestError("full-sync clock must return a timezone-aware timestamp")
        fingerprint = full_sync_config_fingerprint(
            catalog_plan.config_fingerprint,
            playlist_plan.config_fingerprint,
            deletion_plan.config_fingerprint,
            scope_policy,
        )
        try:
            return FullSyncPlan(
                plan_id=plan_id,
                created_at=created_at,
                left_device_id=left_device.device_id,
                right_device_id=right_device.device_id,
                topology=catalog_plan.topology,
                scope_policy=scope_policy,
                catalog_plan=catalog_plan,
                playlist_plan=playlist_plan,
                deletion_plan=deletion_plan,
                config_fingerprint=fingerprint,
            )
        except ValueError as exc:
            raise FullSyncPlanningError(
                f"the full-sync plan is inconsistent: {exc}",
                code="full_sync_plan_invalid",
            ) from exc

    def _missing_master_playlists(
        self,
        playlist_plan: FrozenPlaylistPlan,
        preparation: PlaylistSyncPreparation,
        left_id: DeviceId,
        right_id: DeviceId,
    ) -> tuple[FrozenPlaylistPlan, tuple[PlaylistDeletion, ...]]:
        """Report or delete master playlists proven absent on the leader side."""
        mode = self._settings.missing_playlists
        if mode is MissingPlaylistsMode.KEEP:
            return playlist_plan, ()
        sources = {pair.pair_id: pair.source_config for pair in preparation.pairs}
        pairs: list[FrozenPairPlan] = []
        deletions: list[PlaylistDeletion] = []
        for pair in playlist_plan.pairs:
            source = sources.get(pair.pair_id)
            case = _master_missing_case(pair, left_id, right_id) if source is not None else None
            if source is None or case is None:
                pairs.append(pair)
                continue
            if mode is MissingPlaylistsMode.REPORT:
                pairs.append(_downgraded_master_pair(pair))
                continue
            deletion = _playlist_deletion(pair, source, case, left_id, right_id)
            if deletion is None:
                pairs.append(pair)
                continue
            pairs.append(_downgraded_master_pair(pair))
            deletions.append(deletion)
        return replace(playlist_plan, pairs=tuple(pairs)), tuple(deletions)

    async def _seal_deletion(
        self,
        *,
        catalog_plan: FrozenSyncPlan,
        candidates: DeletionCandidatePlan,
        devices: Mapping[DeviceId, Device],
        left: DeviceEntry,
        right: DeviceEntry,
        selected: SelectedPlaylistPairs,
        scope_policy: ScopePolicy,
        playlist_plan: FrozenPlaylistPlan,
        playlist_deletes: tuple[PlaylistDeletion, ...] = (),
    ) -> FullSyncDeletionPlan:
        policy = self._settings.deletion_playlists
        rewritten = frozenset(
            (write.target.location.device_id.value, location_keys(write.target.location).path_key)
            for write in playlist_plan.writes
        )
        needs_purge = bool(
            candidates.playlist_purge_track_ids
            and candidates.purge_path_keys
            and selected.pairs
            and policy.purge
            and policy.unsupported == "block"
        )
        if not needs_purge:
            return await self._deletion.seal(
                plan=catalog_plan,
                candidates=candidates,
                devices=devices,
                guards=None,
                selected=selected,
                policy=policy,
                scope_policy=scope_policy,
                excluded_locations=rewritten,
                missing_playlists=self._settings.missing_playlists,
                playlist_deletes=playlist_deletes,
            )
        if self._provider is None:
            raise FullSyncPlanningError(
                "playlist purge requires a device transport provider",
                code="playlist_purge_blocked",
            )
        leases: list[TransportLeaseProtocol] = []
        try:
            left_lease = await self._provider.acquire(left)
            leases.append(left_lease)
            right_lease = await self._provider.acquire(right)
            leases.append(right_lease)
            guards = DeletionGuards(
                {
                    left.device_id: (left, left_lease.device),
                    right.device_id: (right, right_lease.device),
                },
                self._reader_factory,
                self._publisher_factory,
            )
            return await self._deletion.seal(
                plan=catalog_plan,
                candidates=candidates,
                devices=devices,
                guards=guards,
                selected=selected,
                policy=policy,
                scope_policy=scope_policy,
                excluded_locations=rewritten,
                missing_playlists=self._settings.missing_playlists,
                playlist_deletes=playlist_deletes,
            )
        finally:
            for lease in reversed(leases):
                with contextlib.suppress(BaseException):
                    await lease.aclose()

    async def _stale_target_tracks(
        self,
        catalog_plan: FrozenSyncPlan,
        devices: Mapping[DeviceId, Device],
    ) -> tuple[Track, ...]:
        """Track owners whose only known location is an absent COPY target.

        Catalog scans are additive and never delete rows for files that
        disappeared. Such a stale row owns the COPY target path and would make
        the final ingest conflict even though the catalog planner proved the
        exact target absent. A single-location stale row is safe to remove as
        part of the confirmed full-sync deletion plan; anything broader stays a
        blocking conflict.
        """
        copies = [action for action in catalog_plan.actions if action.kind is SyncActionKind.COPY]
        if not copies:
            return ()
        keys = [
            (action.source.device_id, location_keys(action.source).path_key)
            for action in copies
            if action.source is not None
        ]
        keys.extend((action.target.device_id, location_keys(action.target).path_key) for action in copies)
        async with self._uow_factory() as uow:
            owners = await uow.catalog.lookup_locations(keys)
        stale: dict[str, Track] = {}
        for action in copies:
            if action.source is None:
                continue
            source = owners.get((action.source.device_id.value, location_keys(action.source).path_key))
            target = owners.get((action.target.device_id.value, location_keys(action.target).path_key))
            if source is None or target is None or target.track_id == source.track_id:
                continue
            known = target.locations or frozenset()
            if not target.is_deleted and len(known) == 1 and next(iter(known)) == action.target:
                stale[target.track_id.value] = target
        return tuple(stale[key] for key in sorted(stale))

    async def _projection(
        self,
        catalog_plan: FrozenSyncPlan,
        devices: Mapping[DeviceId, Device],
        *,
        stale_ids: frozenset[str] = frozenset(),
    ) -> CopyProjection:
        copies = [action for action in catalog_plan.actions if action.kind is SyncActionKind.COPY]
        if not copies:
            return CopyProjection()
        keys = [
            (
                action.source.device_id,
                location_keys(action.source).path_key,
            )
            for action in copies
            if action.source is not None
        ]
        target_keys = [(action.target.device_id, location_keys(action.target).path_key) for action in copies]
        async with self._uow_factory() as uow:
            owners = await uow.catalog.lookup_locations(keys + target_keys)
        projected: dict[tuple[str, str], ProjectedCopy] = {}
        for action in copies:
            assert action.source is not None
            device_key = location_keys(action.source).path_key
            track: Track | None = owners.get((action.source.device_id.value, device_key))
            if track is None:
                continue
            target_key = location_keys(action.target).path_key
            target_owner = owners.get((action.target.device_id.value, target_key))
            if (
                target_owner is not None
                and target_owner.track_id != track.track_id
                and target_owner.track_id.value not in stale_ids
            ):
                raise FullSyncPlanningError(
                    "a COPY target path already belongs to another catalog track: "
                    f"{action.target.raw_path!r} is owned by {target_owner.track_id.value!r}, "
                    f"source track is {track.track_id.value!r}",
                    code="target_catalog_owner_conflict",
                )
            assert action.expected_size is not None
            assert action.expected_modified_at is not None
            identity = (track.track_id.value, action.target.device_id.value)
            if identity in projected:
                continue
            projected[identity] = ProjectedCopy(
                track_id=track.track_id,
                target=action.target,
                expected_size=action.expected_size,
                expected_modified_at=action.expected_modified_at,
                expected_sha256=action.expected_sha256,
            )
        return CopyProjection(copies=tuple(sorted(projected.values(), key=lambda item: item.location_key)))


def _master_missing_case(pair: FrozenPairPlan, left_id: DeviceId, right_id: DeviceId) -> str | None:
    """Classify a master-missing pair as follower-present or both-absent."""
    if pair.mode != "master" or pair.leader_device_id not in (left_id, right_id):
        return None
    leader_is_left = pair.leader_device_id == left_id
    leader_fact = pair.left if leader_is_left else pair.right
    follower_fact = pair.right if leader_is_left else pair.left
    follower_id = right_id if leader_is_left else left_id
    if leader_fact is not None:
        return None
    if not any(
        issue.code in {"playlist_missing", "playlist_create_wrong_direction"}
        and issue.device_id == pair.leader_device_id
        for issue in pair.issues
    ):
        return None
    if any(
        issue.blocking and issue.code not in {"playlist_missing", "playlist_create_wrong_direction"}
        for issue in pair.issues
    ):
        return None
    if follower_fact is not None:
        return "follower_present"
    if not any(issue.code == "playlist_missing" and issue.device_id == follower_id for issue in pair.issues):
        return None
    return "both_absent"


def _downgraded_master_pair(pair: FrozenPairPlan) -> FrozenPairPlan:
    """Turn master-missing blocking findings into review-only information."""
    return replace(
        pair,
        issues=tuple(
            replace(issue, blocking=False)
            if issue.blocking and issue.code in {"playlist_missing", "playlist_create_wrong_direction"}
            else issue
            for issue in pair.issues
        ),
    )


def _playlist_deletion(
    pair: FrozenPairPlan,
    source: PlaylistPair,
    case: str,
    left_id: DeviceId,
    right_id: DeviceId,
) -> PlaylistDeletion | None:
    """Build the guarded file deletion of one master-missing pair."""
    leader_is_left = pair.leader_device_id == left_id
    follower_fact = pair.right if leader_is_left else pair.left
    if case == "follower_present":
        if follower_fact is None or follower_fact.sha256 is None:
            return None
        target = DeletionTarget(
            location=follower_fact.location,
            expected=FilePrecondition(
                size=follower_fact.size,
                modified_at=follower_fact.modified_at,
            ),
            sha256=follower_fact.sha256,
        )
        cleanup_only = False
    else:
        follower_id = right_id if leader_is_left else left_id
        ref = source.refs.get(follower_id.value)
        if ref is None:
            return None
        try:
            location = DeviceLocation(device_id=follower_id, raw_path=ref.path)
        except DomainError:
            return None
        target = DeletionTarget(location=location, expected=None, sha256=None)
        cleanup_only = True
    return PlaylistDeletion(
        pair_id=pair.pair_id,
        manual=source.source is PlaylistPairSource.MANUAL,
        target=target,
        expected_pair_digest=playlist_pair_digest(source),
        cleanup_only=cleanup_only,
    )


def _missing_entry_warnings(plan: FrozenPlaylistPlan) -> tuple[FullSyncWarning, ...]:
    """Nonblocking report warnings for playlist lines absent on both sides."""
    warnings: list[FullSyncWarning] = []
    for pair in plan.pairs:
        for issue in pair.issues:
            if issue.code != "missing_entry":
                continue
            warnings.append(
                FullSyncWarning(
                    code="missing_entry",
                    severity=WarningSeverity.INFO,
                    message=f"playlist line {issue.line} is missing on both devices; it is reported only",
                    device_id=issue.device_id,
                    path=_pair_path(pair, issue.device_id),
                )
            )
    return tuple(warnings)


def _pair_path(pair: FrozenPairPlan, device_id: DeviceId | None) -> str | None:
    facts = [fact for fact in (pair.left, pair.right) if fact is not None]
    if device_id is not None:
        for fact in facts:
            if fact.location.device_id == device_id:
                return fact.location.raw_path
    return facts[0].location.raw_path if facts else None


def _device(entry: DeviceEntry) -> Device:
    if entry.device is None:
        raise InvalidRequestError(f"device {entry.device_id.value!r} has no validated descriptor")
    return entry.device


__all__ = ["FullSyncPlanner"]
