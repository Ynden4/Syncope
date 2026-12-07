"""Playlist sync planning: frozen scope, translation, merge and sealed writes.

Planning reads current bytes on both selected devices, translates occurrences,
merges according to the effective pair mode, applies each side's duplicate mode
and renders replacements only when the intended sequence really changes. The
result is a deeply immutable `FrozenPlaylistPlan` with exact playlist and audio
guards; no device mutation happens here.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

from syncope.application.devices.ports import DeviceRegistryProtocol, DeviceTransportProviderProtocol
from syncope.application.dto.devices import DeviceEntry
from syncope.application.errors import DeviceDisabledError, InvalidRequestError
from syncope.application.evidence import HashingBudget, full_sha256
from syncope.application.matching.ports import MatchingSideScope, MatchSide
from syncope.application.matching.service import MatchingService
from syncope.application.playlists.sync.discovery import score_playlist_pairs
from syncope.application.playlists.sync.errors import (
    DiscoveryLimitError,
    InvalidPlaylistSyncPlanError,
    MergeTranslationError,
    PlaylistCopyClaimedError,
    PlaylistCopyMissingError,
    PlaylistCopyUnresolvedError,
    PlaylistPlanLimitError,
    PlaylistSyncReadError,
    PlaylistTranslationError,
)
from syncope.application.playlists.sync.merge import (
    DedupeCandidate,
    DedupeResult,
    dedupe_occurrences,
    merge_peer,
)
from syncope.application.playlists.sync.missing import (
    MissingEntriesPolicy,
    MissingScope,
    MissingScopeSpec,
    MissingSide,
)
from syncope.application.playlists.sync.models import (
    AudioGuard,
    CopyProjection,
    CreatedPairLink,
    DuplicateMode,
    DuplicateOccurrence,
    FrozenPairPlan,
    FrozenPlaylistPlan,
    Issue,
    MissingPlaylistTarget,
    PairMode,
    PlaylistWrite,
    PlaylistWriteKind,
    TrackOccurrence,
)
from syncope.application.playlists.sync.pairing import (
    PlaylistPairDiscovery,
    PlaylistPairStoreProtocol,
    reserved_sides,
)
from syncope.application.playlists.sync.planner_models import (
    PLANNING_ALGORITHM_VERSION,
    FrozenPlaylistPair,
    PlaylistSyncPreparation,
    _StaticPairStore,
)
from syncope.application.playlists.sync.planner_support import (
    _both_sides_playlist_missing,
    _created_pair_id,
    _created_pair_plan,
    _device_payload,
    _exact_root,
    _header_keys,
    _issue,
    _issue_sort_key,
    _merge_removed,
    _ref_payload,
    _same_sequence,
    _translate_or_project,
)
from syncope.application.playlists.sync.reads import (
    PlaylistCopy,
    PlaylistReadBudget,
    PlaylistSyncReads,
    PlaylistTargetState,
    TranslationContext,
    identity_scope,
)
from syncope.application.settings.enums import (
    MASTER_BIDIRECTIONAL,
    MissingEntriesMode,
    PlaylistMatchKind,
    PlaylistPairSource,
)
from syncope.application.settings.pairs import (
    DirectoryPairs,
    PlaylistPair,
    PlaylistPairs,
    PlaylistRef,
    infer_device_kind,
)
from syncope.application.settings.policies import PlaylistSyncSettings
from syncope.domain.devices.models import Device, DeviceId, RootRole, device_path, owning_root
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.playlists.errors import PlaylistRenderLimitError, UnsupportedPlaylistMetadataError
from syncope.domain.playlists.models import PlaylistFormat, PlaylistId
from syncope.domain.playlists.paths import normalize_playlist_location, validate_playlist_location
from syncope.domain.playlists.render import render_m3u8
from syncope.domain.sync.models import FileEvidence
from syncope.exceptions import DomainError

MAX_PLANNED_READ_BYTES = 64 * 1024 * 1024
MAX_DEDUPE_FILE_BYTES = 512 * 1024 * 1024


class PlaylistSyncPlanner:
    """Freeze a request, then read, merge and seal one playlist sync plan."""

    def __init__(
        self,
        reads: PlaylistSyncReads,
        registry: DeviceRegistryProtocol,
        provider: DeviceTransportProviderProtocol,
        settings: PlaylistSyncSettings,
        pairs: PlaylistPairs,
        *,
        directory_pairs: DirectoryPairs | None = None,
        pairs_store: PlaylistPairStoreProtocol | None = None,
        matching: MatchingService | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        plan_id_factory: Callable[[], str] = lambda: uuid4().hex,
    ) -> None:
        self._reads = reads
        self._registry = registry
        self._provider = provider
        self._settings = settings
        self._pairs = pairs
        self._directory_pairs = directory_pairs
        self._pairs_store = pairs_store
        self._matching = matching
        self._clock = clock
        self._plan_id_factory = plan_id_factory
        self._reserved_created: frozenset[tuple[str, str]] = frozenset()

    async def _pairs_snapshot(self) -> PlaylistPairs:
        """Read the pair store at preparation/preflight time."""
        if self._pairs_store is not None:
            return await self._pairs_store.load_or_empty()
        return self._pairs

    # ----------------------------------------------------------------- prepare

    async def prepare(
        self,
        left: DeviceId,
        right: DeviceId,
        pair_id: str | None,
        *,
        pair_ids: Sequence[str] | None = None,
        missing_entries_mode: MissingEntriesMode | None = None,
    ) -> PlaylistSyncPreparation:
        """Validate the selected devices and freeze the pair scope."""
        if left == right:
            raise InvalidRequestError("playlist sync requires two different devices")
        left_entry = self._registry.get(left)
        right_entry = self._registry.get(right)
        for entry in (left_entry, right_entry):
            if not entry.enabled:
                raise DeviceDisabledError(f"device {entry.device_id.value!r} is disabled")
            if entry.device is None:
                raise InvalidRequestError(f"device {entry.device_id.value!r} has no usable descriptor")
            reason = self._provider.unavailable_reason(entry)
            if reason is not None:
                raise InvalidRequestError(reason)
        if left_entry.kind is right_entry.kind:
            raise InvalidRequestError("playlist sync requires devices of opposite kinds")
        if self._settings.playlist_format is not PlaylistFormat.M3U8:
            raise InvalidRequestError("playlist sync requires the m3u8 playlist format")
        if PlaylistFormat.M3U8 not in self._settings.playlist_extensions:
            raise InvalidRequestError("playlist sync requires m3u8 to be enabled")

        current_pairs = await self._pairs_snapshot()
        create_missing = self._settings.create_missing
        selected: list[FrozenPlaylistPair] = []
        reserved_created = reserved_sides(current_pairs, self._registry)
        if pair_id is not None:
            pair = next((item for item in current_pairs.pairs if item.id == pair_id), None)
            if pair is None:
                raise InvalidRequestError(f"unknown playlist pair id: {pair_id!r}")
            if not pair.enabled:
                raise InvalidRequestError(f"playlist pair {pair_id!r} is disabled")
            if not set(pair.refs).issubset({left.value, right.value}):
                raise InvalidRequestError(f"playlist pair {pair_id!r} does not match the selected devices")
            if set(pair.refs) != {left.value, right.value} and not create_missing:
                raise InvalidRequestError(f"playlist pair {pair_id!r} is incomplete and create_missing is disabled")
            selected.append(await self._freeze_pair(pair, left_entry, right_entry, strict=True))
        else:
            wanted = None if pair_ids is None else set(pair_ids)
            for pair in sorted(current_pairs.pairs, key=lambda item: item.id):
                if wanted is not None and pair.id not in wanted:
                    continue
                if not pair.enabled or not set(pair.refs).issubset({left.value, right.value}):
                    continue
                if len(pair.refs) != 2 and not create_missing:
                    continue
                if create_missing and len(pair.refs) != 2:
                    # An incomplete enabled pair is an explicit create intent; never
                    # turn its missing side into a second synthetic direction.
                    for device_id, ref in pair.refs.items():
                        try:
                            entry = left_entry if device_id == left.value else right_entry
                            if entry.device is None:
                                continue
                            resolved = normalize_playlist_location(
                                entry.device,
                                DeviceLocation(device_id=entry.device_id, raw_path=ref.path),
                            )
                        except DomainError:
                            continue
                        reserved_created.add((resolved.device_id.value, location_keys(resolved).path_key))
                selected.append(await self._freeze_pair(pair, left_entry, right_entry, strict=False))
        self._reserved_created = frozenset(reserved_created)

        selected = self._freeze_collisions(selected, left_entry, right_entry)
        effective_mode = missing_entries_mode or self._settings.missing_entries
        fingerprint = self._fingerprint(left_entry, right_entry, tuple(selected), pair_id, effective_mode)
        return PlaylistSyncPreparation(
            left_entry=left_entry,
            right_entry=right_entry,
            pairs=tuple(selected),
            requested_pair_id=pair_id,
            config_fingerprint=fingerprint,
            missing_entries_mode=effective_mode,
        )

    async def _freeze_pair(
        self,
        pair: PlaylistPair,
        left_entry: DeviceEntry,
        right_entry: DeviceEntry,
        *,
        strict: bool,
    ) -> FrozenPlaylistPair:
        issues: list[Issue] = []
        left_ref = pair.refs.get(left_entry.device_id.value)
        right_ref = pair.refs.get(right_entry.device_id.value)
        unsupported = False
        for ref, entry in ((left_ref, left_entry), (right_ref, right_entry)):
            if ref is None:
                continue
            if infer_device_kind(ref.path) is not entry.kind or not ref.path.lower().endswith(".m3u8"):
                issues.append(_issue("playlist_ref_mismatch", entry.device_id, None))
                unsupported = True
        if unsupported and strict:
            raise InvalidRequestError(f"playlist pair {pair.id!r} has unsupported references")

        leader: DeviceId | None = None
        if pair.master == MASTER_BIDIRECTIONAL:
            candidate: str | None = None
        elif pair.master is not None:
            candidate = pair.master
        elif self._settings.devices_master == MASTER_BIDIRECTIONAL:
            candidate = None
        else:
            candidate = self._settings.devices_master
        if candidate is None:
            leader = None
        elif candidate in (left_entry.device_id.value, right_entry.device_id.value):
            leader = DeviceId(candidate)
        else:
            issues.append(_issue("leader_out_of_scope", None, None))
        mode: PairMode = "bidirectional" if leader is None else "master"

        for ref, entry in ((left_ref, left_entry), (right_ref, right_entry)):
            if ref is None:
                continue
            if entry.device is None:
                issues.append(_issue("playlist_ref_mismatch", entry.device_id, None))
                unsupported = True
                continue
            try:
                location = DeviceLocation(device_id=entry.device_id, raw_path=ref.path)
                validate_playlist_location(entry.device, location)
                resolved = normalize_playlist_location(entry.device, location)
            except DomainError:
                issues.append(_issue("playlist_ref_mismatch", entry.device_id, None))
                unsupported = True
                continue
            canonical_ref = PlaylistRef(
                playlist_id=ref.playlist_id,
                path=resolved.raw_path,
                name=ref.name,
                duplicates=ref.duplicates,
            )
            if ref is left_ref:
                left_ref = canonical_ref
            else:
                right_ref = canonical_ref
            if ref.playlist_id is not None:
                header = await self._reads.get_playlist_header(PlaylistId(ref.playlist_id))
                if header is None:
                    issues.append(_issue("playlist_ref_mismatch", entry.device_id, None))
                else:
                    try:
                        header_location = DeviceLocation(device_id=entry.device_id, raw_path=header.raw_path)
                        validate_playlist_location(entry.device, header_location)
                        header_resolved = normalize_playlist_location(entry.device, header_location)
                    except DomainError:
                        issues.append(_issue("playlist_ref_mismatch", entry.device_id, None))
                    else:
                        if (
                            header.device_id != entry.device_id
                            or location_keys(header_resolved).path_key != location_keys(resolved).path_key
                        ):
                            issues.append(_issue("playlist_ref_mismatch", entry.device_id, None))
        if unsupported and strict:
            raise InvalidRequestError(f"playlist pair {pair.id!r} has unsupported references")

        if left_ref is None or right_ref is None:
            source_ref = right_ref if left_ref is None else left_ref
            source_entry = right_entry if left_ref is None else left_entry
            destination_entry = left_entry if left_ref is None else right_entry
            if source_ref is None:
                issues.append(_issue("playlist_create_no_target", destination_entry.device_id, None))
                unsupported = True
            elif not self._settings.create_missing:
                issues.append(_issue("playlist_missing", destination_entry.device_id, None))
                unsupported = True
            else:
                mapped = self._mapped_ref(source_entry, destination_entry, source_ref)
                if mapped is None:
                    issues.append(_issue("playlist_create_no_target", destination_entry.device_id, None))
                    return FrozenPlaylistPair(
                        pair_id=pair.id,
                        mode=mode,
                        leader_device_id=leader,
                        left_ref=left_ref,
                        right_ref=right_ref,
                        left_duplicates=(left_ref.duplicates if left_ref is not None else None)
                        or self._settings.duplicates,
                        right_duplicates=(right_ref.duplicates if right_ref is not None else None)
                        or self._settings.duplicates,
                        issues=tuple(sorted(issues, key=_issue_sort_key)),
                        source_config=pair,
                    )
                if left_ref is None:
                    left_ref = mapped
                else:
                    right_ref = mapped

        return FrozenPlaylistPair(
            pair_id=pair.id,
            mode=mode,
            leader_device_id=leader,
            left_ref=left_ref,
            right_ref=right_ref,
            left_duplicates=(left_ref.duplicates if left_ref is not None else None) or self._settings.duplicates,
            right_duplicates=(right_ref.duplicates if right_ref is not None else None) or self._settings.duplicates,
            issues=tuple(sorted(issues, key=_issue_sort_key)),
            source_config=pair,
        )

    def _mapped_ref(
        self,
        source_entry: DeviceEntry,
        destination_entry: DeviceEntry,
        source_ref: PlaylistRef,
    ) -> PlaylistRef | None:
        """Build a missing destination ref from the source playlist root and directory mapping."""
        source_device = source_entry.device
        destination_device = destination_entry.device
        if source_device is None or destination_device is None or self._directory_pairs is None:
            return None
        source_root = owning_root(source_device, source_ref.path)
        if source_root is None or RootRole.PLAYLISTS not in source_root.roles:
            return None
        source_path = device_path(source_device.kind, source_ref.path)
        root_path = device_path(source_device.kind, source_root.raw)
        try:
            relative = source_path.relative_to(root_path)
        except ValueError:
            return None
        destination_root: str | None = None
        for directory_pair in self._directory_pairs.pairs:
            raw = directory_pair.paths.get(source_device.device_id.value)
            if raw is None:
                continue
            if device_path(source_device.kind, raw) != root_path:
                continue
            candidate = directory_pair.paths.get(destination_device.device_id.value)
            if candidate is not None and RootRole.PLAYLISTS in directory_pair.roles_for(
                destination_device.device_id.value
            ):
                destination_root = candidate
            break
        if destination_root is None:
            destination_root = self._directory_pairs.playlist_targets.get(destination_device.device_id.value)
        if destination_root is None:
            return None
        target = str(device_path(destination_device.kind, destination_root) / relative)
        try:
            validate_playlist_location(
                destination_device,
                DeviceLocation(device_id=destination_device.device_id, raw_path=target),
            )
        except DomainError:
            return None
        return PlaylistRef(
            playlist_id=None,
            path=target,
            name=source_ref.name,
            duplicates=source_ref.duplicates,
        )

    @staticmethod
    def _freeze_collisions(
        selected: Sequence[FrozenPlaylistPair],
        left_entry: DeviceEntry,
        right_entry: DeviceEntry,
    ) -> list[FrozenPlaylistPair]:
        pairs = list(selected)
        seen: dict[tuple[str, str], int] = {}
        for index, pair in enumerate(pairs):
            for ref, entry in ((pair.left_ref, left_entry), (pair.right_ref, right_entry)):
                if ref is None or entry.device is None:
                    continue
                try:
                    location = DeviceLocation(device_id=entry.device_id, raw_path=ref.path)
                    validate_playlist_location(entry.device, location)
                    resolved = normalize_playlist_location(entry.device, location)
                except DomainError:
                    continue
                key = (resolved.device_id.value, location_keys(resolved).path_key)
                previous = seen.get(key)
                if previous is None:
                    seen[key] = index
                    continue
                collision = _issue("target_collision", entry.device_id, None)
                pairs[index] = replace(
                    pairs[index],
                    issues=tuple(sorted((*pairs[index].issues, collision), key=_issue_sort_key)),
                )
                if previous != index:
                    pairs[previous] = replace(
                        pairs[previous],
                        issues=tuple(sorted((*pairs[previous].issues, collision), key=_issue_sort_key)),
                    )
        return pairs

    def _fingerprint(
        self,
        left_entry: DeviceEntry,
        right_entry: DeviceEntry,
        pairs: Sequence[FrozenPlaylistPair],
        requested_pair_id: str | None,
        missing_entries_mode: MissingEntriesMode,
    ) -> str:
        payload = {
            "algorithm_version": PLANNING_ALGORITHM_VERSION,
            "selection": {
                "left": left_entry.device_id.value,
                "right": right_entry.device_id.value,
                "requested_pair_id": requested_pair_id,
                "all_mode": requested_pair_id is None,
            },
            "global": {
                "master": self._settings.devices_master,
                "duplicates": self._settings.duplicates,
                "create_missing": self._settings.create_missing,
                "missing_entries": missing_entries_mode.value,
                "playlist_extensions": sorted(extension.value for extension in self._settings.playlist_extensions),
                "audio_extensions": sorted(extension.value for extension in self._settings.audio_extensions),
            },
            "devices": [_device_payload(left_entry), _device_payload(right_entry)],
            "pairs": [
                {
                    "id": pair.pair_id,
                    "mode": pair.mode,
                    "leader": None if pair.leader_device_id is None else pair.leader_device_id.value,
                    "left": _ref_payload(pair.left_ref),
                    "right": _ref_payload(pair.right_ref),
                    "left_duplicates": pair.left_duplicates,
                    "right_duplicates": pair.right_duplicates,
                }
                for pair in pairs
            ],
            "matching": dict(self._settings.matching_fingerprint_payload),
        }
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    # -------------------------------------------------------------------- plan

    async def plan(
        self,
        preparation: PlaylistSyncPreparation,
        *,
        projection: CopyProjection | None = None,
        suppressed_path_keys: frozenset[tuple[str, str]] = frozenset(),
        schema_version: int = 2,
        missing_scope: Sequence[MissingScopeSpec] | None = None,
        allow_missing_playlists: bool = False,
    ) -> FrozenPlaylistPlan:
        """Read both sides, merge, dedupe, render and seal the plan.

        `projection` maps catalog COPY tracks onto destinations that do not
        exist yet; `suppressed_path_keys` removes cleanup lines that reference
        files planned for deletion before catalog/audio resolution.
        `missing_scope` selects mirrored track roots for missing-line cleanup;
        `None` derives them from the configured directory pairs.
        """
        if schema_version not in (2, 3):
            raise InvalidRequestError("playlist sync schema version must be 2 or 3")
        projection = projection if projection is not None else CopyProjection()
        left_lease = await self._provider.acquire(preparation.left_entry)
        try:
            right_lease = await self._provider.acquire(preparation.right_entry)
        except BaseException:
            await left_lease.aclose()
            raise
        budget = PlaylistReadBudget(max_bytes=MAX_PLANNED_READ_BYTES)
        hashing = HashingBudget()
        assert preparation.left_entry.device is not None and preparation.right_entry.device is not None
        contexts = {
            (preparation.left_entry.device_id.value, preparation.right_entry.device_id.value): TranslationContext(
                source_entry=preparation.left_entry,
                destination_entry=preparation.right_entry,
                source_device=preparation.left_entry.device,
                destination_device=preparation.right_entry.device,
                source_transport=left_lease.device,
                destination_transport=right_lease.device,
                matching=self._matching,
            ),
            (preparation.right_entry.device_id.value, preparation.left_entry.device_id.value): TranslationContext(
                source_entry=preparation.right_entry,
                destination_entry=preparation.left_entry,
                source_device=preparation.right_entry.device,
                destination_device=preparation.left_entry.device,
                source_transport=right_lease.device,
                destination_transport=left_lease.device,
                matching=self._matching,
            ),
        }
        pairs: list[FrozenPairPlan] = []
        writes: list[PlaylistWrite] = []
        try:
            specs = tuple(missing_scope) if missing_scope is not None else self._directory_scope_specs(preparation)
            missing_policy = MissingEntriesPolicy(
                preparation.missing_entries_mode,
                self._materialize_scopes(preparation, specs, left_lease.device, right_lease.device),
                self._reads.evidence_reader,
            )
            dynamic = await self._synthetic_pairs(preparation, left_lease.device, right_lease.device, budget)
            frozen_pairs = (*preparation.pairs, *dynamic)
            frozen_pairs = tuple(self._freeze_collisions(frozen_pairs, preparation.left_entry, preparation.right_entry))
            for frozen in frozen_pairs:
                pair_plan, pair_writes = await self._plan_pair(
                    frozen,
                    preparation,
                    left_lease.device,
                    right_lease.device,
                    contexts,
                    budget,
                    hashing,
                    projection,
                    suppressed_path_keys,
                    missing_policy,
                    allow_missing_playlists,
                )
                pairs.append(pair_plan)
                writes.extend(pair_writes)
        except DiscoveryLimitError as exc:
            raise PlaylistPlanLimitError(str(exc)) from exc
        finally:
            await right_lease.aclose()
            await left_lease.aclose()

        pairs.sort(key=lambda pair: pair.pair_id)
        writes.sort(key=lambda write: (write.pair_id, write.target.location.device_id.value))
        return FrozenPlaylistPlan(
            plan_id=self._plan_id_factory(),
            created_at=self._clock(),
            left_device_id=preparation.left_entry.device_id,
            right_device_id=preparation.right_entry.device_id,
            requested_pair_id=preparation.requested_pair_id,
            config_fingerprint=preparation.config_fingerprint,
            pairs=tuple(pairs),
            writes=tuple(writes),
            schema_version=3 if schema_version == 3 else 2,
            algorithm_version=3 if schema_version == 3 else 2,
        )

    def _directory_scope_specs(self, preparation: PlaylistSyncPreparation) -> tuple[MissingScopeSpec, ...]:
        """Mirrored track roots of every directory pair of the two devices."""
        if self._directory_pairs is None:
            return ()
        left_id = preparation.left_entry.device_id.value
        right_id = preparation.right_entry.device_id.value
        specs: list[MissingScopeSpec] = []
        for pair in self._directory_pairs.pairs:
            left_raw = pair.paths.get(left_id)
            right_raw = pair.paths.get(right_id)
            if left_raw is None or right_raw is None:
                continue
            if RootRole.TRACKS not in pair.roles_for(left_id) or RootRole.TRACKS not in pair.roles_for(right_id):
                continue
            left_root = _exact_root(preparation.left_entry, left_raw)
            right_root = _exact_root(preparation.right_entry, right_raw)
            if left_root is None or right_root is None:
                continue
            try:
                specs.append(MissingScopeSpec(slot=pair.slot, left_roots=(left_root,), right_roots=(right_root,)))
            except InvalidPlaylistSyncPlanError:
                continue
        return tuple(specs)

    @staticmethod
    def _materialize_scopes(
        preparation: PlaylistSyncPreparation,
        specs: Sequence[MissingScopeSpec],
        left_transport: BaseDevice,
        right_transport: BaseDevice,
    ) -> tuple[MissingScope, ...]:
        """Bind each spec to the acquired transports; invalid specs keep lines."""
        scopes: list[MissingScope] = []
        for spec in specs:
            try:
                left = tuple(
                    MissingSide(entry=preparation.left_entry, transport=left_transport, root=root)
                    for root in spec.left_roots
                )
                right = tuple(
                    MissingSide(entry=preparation.right_entry, transport=right_transport, root=root)
                    for root in spec.right_roots
                )
                scopes.append(MissingScope(slot=spec.slot, left=left, right=right))
            except InvalidPlaylistSyncPlanError:
                continue
        return tuple(scopes)

    async def _synthetic_pairs(
        self,
        preparation: PlaylistSyncPreparation,
        left_transport: BaseDevice,
        right_transport: BaseDevice,
        budget: PlaylistReadBudget,
    ) -> tuple[FrozenPlaylistPair, ...]:
        """Read-only unpaired discovery; nothing is synthesized from incomplete proof."""
        if not self._settings.create_missing:
            return ()
        left_entry = preparation.left_entry
        right_entry = preparation.right_entry
        if left_entry.device is None or right_entry.device is None:
            return ()
        current = await self._pairs_snapshot()
        reserved = set(reserved_sides(current, self._registry)) | set(self._reserved_created)
        for pair in preparation.pairs:
            for ref, entry in ((pair.left_ref, left_entry), (pair.right_ref, right_entry)):
                if ref is None:
                    continue
                if entry.device is None:
                    continue
                try:
                    resolved = normalize_playlist_location(
                        entry.device,
                        DeviceLocation(device_id=entry.device_id, raw_path=ref.path),
                    )
                except DomainError:
                    continue
                reserved.add((resolved.device_id.value, location_keys(resolved).path_key))
        discovery = PlaylistPairDiscovery(
            self._reads,
            self._registry,
            self._provider,
            self._pairs_store if self._pairs_store is not None else _StaticPairStore(current),
        )
        try:
            left_headers = await self._reads.list_headers(left_entry.device)
            right_headers = await self._reads.list_headers(right_entry.device)
            left_live = await self._reads.live_playlist_keys(left_entry, left_transport)
            right_live = await self._reads.live_playlist_keys(right_entry, right_transport)
            if left_live is None or right_live is None:
                return ()
            if left_live != _header_keys(left_entry, left_headers) or right_live != _header_keys(
                right_entry, right_headers
            ):
                return ()
            scopes = (
                identity_scope(left_entry.device, MatchSide.LOCAL),
                identity_scope(right_entry.device, MatchSide.REMOTE),
            )
            left_candidates, left_complete = await discovery.candidates(
                left_entry,
                left_transport,
                left_headers,
                reserved,
                budget,
                scopes,
            )
            right_candidates, right_complete = await discovery.candidates(
                right_entry,
                right_transport,
                right_headers,
                reserved,
                budget,
                scopes,
            )
        except DiscoveryLimitError:
            raise
        if not left_complete or not right_complete:
            return ()
        if score_playlist_pairs(left_candidates, right_candidates):
            return ()

        leader = self._default_leader(left_entry, right_entry)
        mode: PairMode = "bidirectional" if leader is None else "master"
        result: list[FrozenPlaylistPair] = []
        for candidate, source_entry, destination_entry in (
            *((candidate, left_entry, right_entry) for candidate in left_candidates),
            *((candidate, right_entry, left_entry) for candidate in right_candidates),
        ):
            assert source_entry.device is not None and destination_entry.device is not None
            try:
                resolved = normalize_playlist_location(
                    source_entry.device,
                    DeviceLocation(device_id=candidate.device_id, raw_path=candidate.location.raw_path),
                )
            except DomainError:
                continue
            source_ref = PlaylistRef(
                playlist_id=None if candidate.playlist_id is None else candidate.playlist_id.value,
                path=resolved.raw_path,
                name=candidate.name,
                duplicates=None,
            )
            mapped = self._mapped_ref(source_entry, destination_entry, source_ref)
            issues: list[Issue] = []
            if mapped is None:
                issues.append(_issue("playlist_create_no_target", destination_entry.device_id, None))
            if leader is not None and leader != source_entry.device_id:
                issues.append(_issue("playlist_create_wrong_direction", destination_entry.device_id, None))
            left_ref = source_ref if source_entry is left_entry else mapped
            right_ref = mapped if source_entry is left_entry else source_ref
            result.append(
                FrozenPlaylistPair(
                    pair_id=_created_pair_id(
                        left_entry,
                        left_ref.path if left_ref is not None else "",
                        right_entry,
                        right_ref.path if right_ref is not None else None,
                    ),
                    mode=mode,
                    leader_device_id=leader,
                    left_ref=left_ref,
                    right_ref=right_ref,
                    left_duplicates=left_ref.duplicates or self._settings.duplicates
                    if left_ref is not None
                    else self._settings.duplicates,
                    right_duplicates=right_ref.duplicates or self._settings.duplicates
                    if right_ref is not None
                    else self._settings.duplicates,
                    issues=tuple(issues),
                    source_config=None,
                )
            )
        return tuple(result)

    def _default_leader(self, left_entry: DeviceEntry, right_entry: DeviceEntry) -> DeviceId | None:
        if self._settings.devices_master == MASTER_BIDIRECTIONAL:
            return None
        if self._settings.devices_master == left_entry.device_id.value:
            return left_entry.device_id
        if self._settings.devices_master == right_entry.device_id.value:
            return right_entry.device_id
        return None

    async def _plan_pair(
        self,
        frozen: FrozenPlaylistPair,
        preparation: PlaylistSyncPreparation,
        left_transport: BaseDevice,
        right_transport: BaseDevice,
        contexts: Mapping[tuple[str, str], TranslationContext],
        budget: PlaylistReadBudget,
        hashing: HashingBudget,
        projection: CopyProjection,
        suppressed_path_keys: frozenset[tuple[str, str]],
        missing_policy: MissingEntriesPolicy,
        allow_missing_playlists: bool,
    ) -> tuple[FrozenPairPlan, tuple[PlaylistWrite, ...]]:
        left_entry = preparation.left_entry
        right_entry = preparation.right_entry
        assert left_entry.device is not None and right_entry.device is not None
        issues = list(frozen.issues)
        if frozen.left_ref is None and frozen.right_ref is None:
            return (
                FrozenPairPlan(
                    pair_id=frozen.pair_id,
                    mode=frozen.mode,
                    leader_device_id=frozen.leader_device_id,
                    left=None,
                    right=None,
                    left_duplicates=frozen.left_duplicates,
                    right_duplicates=frozen.right_duplicates,
                    issues=tuple(sorted(issues, key=_issue_sort_key)),
                ),
                (),
            )
        if frozen.left_ref is None or frozen.right_ref is None:
            return (
                FrozenPairPlan(
                    pair_id=frozen.pair_id,
                    mode=frozen.mode,
                    leader_device_id=frozen.leader_device_id,
                    left=None,
                    right=None,
                    left_duplicates=frozen.left_duplicates,
                    right_duplicates=frozen.right_duplicates,
                    issues=tuple(sorted(issues, key=_issue_sort_key)),
                ),
                (),
            )
        assert frozen.left_ref is not None and frozen.right_ref is not None
        left_location = DeviceLocation(device_id=left_entry.device_id, raw_path=frozen.left_ref.path)
        right_location = DeviceLocation(device_id=right_entry.device_id, raw_path=frozen.right_ref.path)
        scopes = (
            identity_scope(left_entry.device, MatchSide.LOCAL),
            identity_scope(right_entry.device, MatchSide.REMOTE),
        )
        left_copy = await self._read_side(
            left_entry,
            left_transport,
            left_location,
            budget,
            issues,
            scopes,
            suppressed_path_keys,
            projection,
            missing_policy,
        )
        right_copy = await self._read_side(
            right_entry,
            right_transport,
            right_location,
            budget,
            issues,
            scopes,
            suppressed_path_keys,
            projection,
            missing_policy,
        )
        if any(copy is not None and copy.missing_reports for copy in (left_copy, right_copy)):
            return (
                FrozenPairPlan(
                    pair_id=frozen.pair_id,
                    mode=frozen.mode,
                    leader_device_id=frozen.leader_device_id,
                    left=None if left_copy is None else left_copy.evidence,
                    right=None if right_copy is None else right_copy.evidence,
                    left_duplicates=frozen.left_duplicates,
                    right_duplicates=frozen.right_duplicates,
                    issues=tuple(sorted(issues, key=_issue_sort_key)),
                ),
                (),
            )
        if left_copy is None and right_copy is None:
            if (
                allow_missing_playlists
                and self._settings.create_missing
                and _both_sides_playlist_missing(issues, left_entry, right_entry)
            ):
                issues = [
                    _issue("playlist_missing", issue.device_id, issue.line, blocking=False)
                    if issue.code == "playlist_missing"
                    else issue
                    for issue in issues
                ]
            return (
                FrozenPairPlan(
                    pair_id=frozen.pair_id,
                    mode=frozen.mode,
                    leader_device_id=frozen.leader_device_id,
                    left=None if left_copy is None else left_copy.evidence,
                    right=None if right_copy is None else right_copy.evidence,
                    left_duplicates=frozen.left_duplicates,
                    right_duplicates=frozen.right_duplicates,
                    issues=tuple(sorted(issues, key=_issue_sort_key)),
                ),
                (),
            )
        if left_copy is None or right_copy is None:
            if not self._settings.create_missing:
                return (
                    FrozenPairPlan(
                        pair_id=frozen.pair_id,
                        mode=frozen.mode,
                        leader_device_id=frozen.leader_device_id,
                        left=None if left_copy is None else left_copy.evidence,
                        right=None if right_copy is None else right_copy.evidence,
                        left_duplicates=frozen.left_duplicates,
                        right_duplicates=frozen.right_duplicates,
                        issues=tuple(sorted(issues, key=_issue_sort_key)),
                    ),
                    (),
                )
            return await self._create_plan(
                frozen,
                left_entry,
                right_entry,
                left_transport,
                right_transport,
                left_copy,
                right_copy,
                contexts,
                issues,
                hashing,
                projection,
            )
        if frozen.source_config is not None and len(frozen.source_config.refs) < 2:
            issues.append(_issue("target_collision", right_entry.device_id, None))
            return (
                FrozenPairPlan(
                    pair_id=frozen.pair_id,
                    mode=frozen.mode,
                    leader_device_id=frozen.leader_device_id,
                    left=left_copy.evidence,
                    right=right_copy.evidence,
                    left_duplicates=frozen.left_duplicates,
                    right_duplicates=frozen.right_duplicates,
                    issues=tuple(sorted(issues, key=_issue_sort_key)),
                ),
                (),
            )

        translated_left: tuple[TrackOccurrence, ...]
        translated_right: tuple[TrackOccurrence, ...]
        try:
            if frozen.mode == "master":
                translated_left, translated_right = await self._master_sequences(
                    frozen,
                    left_entry,
                    right_entry,
                    left_copy,
                    right_copy,
                    contexts,
                    projection,
                )
            else:
                translated_left, translated_right = await self._peer_sequences(
                    left_copy,
                    right_copy,
                    contexts,
                    projection,
                )
        except (PlaylistTranslationError, MergeTranslationError) as exc:
            issues.append(
                _issue(
                    getattr(exc, "code", "track_ambiguous"),
                    None,
                    None,
                )
            )
            return (
                FrozenPairPlan(
                    pair_id=frozen.pair_id,
                    mode=frozen.mode,
                    leader_device_id=frozen.leader_device_id,
                    left=left_copy.evidence,
                    right=right_copy.evidence,
                    left_duplicates=frozen.left_duplicates,
                    right_duplicates=frozen.right_duplicates,
                    issues=tuple(sorted(issues, key=_issue_sort_key)),
                ),
                (),
            )

        pair_duplicates: list[DuplicateOccurrence] = []
        final_left: tuple[TrackOccurrence, ...] = translated_left
        final_right: tuple[TrackOccurrence, ...] = translated_right
        blocked = False
        all_locations: dict[tuple[str, str], DeviceLocation] = {}
        for occurrence in (*translated_left, *translated_right):
            all_locations[(occurrence.location.device_id.value, location_keys(occurrence.location).path_key)] = (
                occurrence.location
            )
        facts_by_key: dict[tuple[str, str], FileEvidence] = {}
        projected_keys = {copy.location_key for copy in projection.copies}
        for device, transport in ((left_entry.device, left_transport), (right_entry.device, right_transport)):
            wanted = tuple(
                location for (device_id, _), location in all_locations.items() if device_id == device.device_id.value
            )
            observed = await self._reads.observe_audio(device, transport, wanted)
            for location, fact in zip(wanted, observed, strict=True):
                key = (device.device_id.value, location_keys(location).path_key)
                if fact is None:
                    if key in projected_keys:
                        continue
                    issues.append(_issue("track_missing", device.device_id, None))
                    blocked = True
                    continue
                facts_by_key[key] = fact
        if blocked:
            return (
                FrozenPairPlan(
                    pair_id=frozen.pair_id,
                    mode=frozen.mode,
                    leader_device_id=frozen.leader_device_id,
                    left=left_copy.evidence,
                    right=right_copy.evidence,
                    left_duplicates=frozen.left_duplicates,
                    right_duplicates=frozen.right_duplicates,
                    issues=tuple(sorted(issues, key=_issue_sort_key)),
                ),
                (),
            )

        for side, sequence, mode, device, transport in (
            ("left", translated_left, frozen.left_duplicates, left_entry.device, left_transport),
            ("right", translated_right, frozen.right_duplicates, right_entry.device, right_transport),
        ):
            result, side_blocked = await self._dedupe_side(
                sequence,
                mode,
                device,
                transport,
                facts_by_key,
                hashing,
                issues,
                projection,
            )
            pair_duplicates.extend(replace(duplicate, device_id=device.device_id) for duplicate in result.duplicates)
            if side == "left":
                final_left = result.occurrences
            else:
                final_right = result.occurrences
            blocked = blocked or side_blocked

        pair_writes: list[PlaylistWrite] = []
        if not blocked:
            for copy, final, pre_dedupe, device in (
                (left_copy, final_left, translated_left, left_entry.device),
                (right_copy, final_right, translated_right, right_entry.device),
            ):
                if _same_sequence(copy.occurrences, final) and not copy.missing_removed:
                    continue
                try:
                    output = render_m3u8(device, copy.location, final)
                except PlaylistRenderLimitError:
                    issues.append(_issue("output_limit", device.device_id, None))
                    blocked = True
                    break
                except UnsupportedPlaylistMetadataError:
                    issues.append(_issue("unsupported_metadata", device.device_id, None))
                    blocked = True
                    break
                except (DomainError, ValueError):
                    issues.append(_issue("playlist_invalid", device.device_id, None))
                    blocked = True
                    break
                text = output.decode("utf-8")
                merge_removed = _merge_removed(copy.occurrences, pre_dedupe) + len(copy.missing_removed)
                duplicates_removed = sum(
                    1 for duplicate in pair_duplicates if duplicate.removed and duplicate.device_id == device.device_id
                )
                pair_writes.append(
                    PlaylistWrite(
                        pair_id=frozen.pair_id,
                        target=copy.evidence,
                        output_utf8=text,
                        output_sha256=hashlib.sha256(output).hexdigest(),
                        entries_before=len(copy.occurrences) + len(copy.missing_removed),
                        entries_after=len(final),
                        merge_removed=merge_removed,
                        duplicates_removed=duplicates_removed,
                    )
                )

        pair_plan = FrozenPairPlan(
            pair_id=frozen.pair_id,
            mode=frozen.mode,
            leader_device_id=frozen.leader_device_id,
            left=left_copy.evidence,
            right=right_copy.evidence,
            left_duplicates=frozen.left_duplicates,
            right_duplicates=frozen.right_duplicates,
            audio_guards=tuple(
                sorted(
                    (
                        *self._audio_guards(final_left, facts_by_key, projection),
                        *self._audio_guards(final_right, facts_by_key, projection),
                    ),
                    key=lambda guard: (
                        guard.fact.location.device_id.value,
                        location_keys(guard.fact.location).path_key,
                    ),
                )
            ),
            issues=tuple(sorted(issues, key=_issue_sort_key)),
            duplicates=tuple(
                sorted(
                    pair_duplicates,
                    key=lambda item: (
                        (item.device_id.value if item.device_id else ""),
                        item.duplicate_position,
                    ),
                )
            ),
        )
        if blocked or pair_plan.blocking:
            return pair_plan, ()
        return pair_plan, tuple(pair_writes)

    async def _read_side(
        self,
        entry: DeviceEntry,
        transport: BaseDevice,
        location: DeviceLocation,
        budget: PlaylistReadBudget,
        issues: list[Issue],
        identity_scopes: Sequence[MatchingSideScope],
        suppressed_path_keys: frozenset[tuple[str, str]],
        projection: CopyProjection,
        missing_policy: MissingEntriesPolicy,
    ) -> PlaylistCopy | None:
        try:
            copy = await self._reads.read_copy(
                entry,
                transport,
                location,
                budget=budget,
                identity_scopes=identity_scopes,
                suppressed_path_keys=suppressed_path_keys,
                projected_copies=projection,
                missing_entries=missing_policy,
            )
        except PlaylistCopyClaimedError:
            issues.append(_issue("playlist_create_claim_present", entry.device_id, None))
        except PlaylistCopyMissingError:
            issues.append(_issue("playlist_missing", entry.device_id, None))
        except PlaylistCopyUnresolvedError as exc:
            issues.append(_issue("entry_unresolved", entry.device_id, exc.line))
        except PlaylistSyncReadError:
            issues.append(_issue("playlist_invalid", entry.device_id, None))
        except DomainError:
            issues.append(_issue("playlist_invalid", entry.device_id, None))
        else:
            for report in copy.missing_reports:
                issues.append(_issue("missing_entry", entry.device_id, report.line, blocking=False))
            return copy
        return None

    async def _create_plan(
        self,
        frozen: FrozenPlaylistPair,
        left_entry: DeviceEntry,
        right_entry: DeviceEntry,
        left_transport: BaseDevice,
        right_transport: BaseDevice,
        left_copy: PlaylistCopy | None,
        right_copy: PlaylistCopy | None,
        contexts: Mapping[tuple[str, str], TranslationContext],
        issues: list[Issue],
        hashing: HashingBudget,
        projection: CopyProjection,
    ) -> tuple[FrozenPairPlan, tuple[PlaylistWrite, ...]]:
        """Build a create action from the sole valid copy and a confirmed absent target."""
        if left_copy is not None:
            source_entry, destination_entry = left_entry, right_entry
            source_copy = left_copy
            destination_ref = frozen.right_ref
            destination_duplicates = frozen.right_duplicates
            source_is_left = True
        else:
            assert right_copy is not None
            source_entry, destination_entry = right_entry, left_entry
            source_copy = right_copy
            destination_ref = frozen.left_ref
            destination_duplicates = frozen.left_duplicates
            source_is_left = False
        if source_copy.missing_reports:
            return _created_pair_plan(frozen, source_copy, source_is_left, issues), ()
        assert destination_ref is not None
        assert source_copy.evidence is not None
        source_device = source_entry.device
        destination_device = destination_entry.device
        assert source_device is not None and destination_device is not None
        source_ref = frozen.left_ref if source_is_left else frozen.right_ref
        assert source_ref is not None

        if not any(
            issue.code == "playlist_missing" and issue.device_id == destination_entry.device_id for issue in issues
        ):
            return _created_pair_plan(frozen, source_copy, source_is_left, issues), ()
        issues[:] = [
            issue
            for issue in issues
            if not (issue.code == "playlist_missing" and issue.device_id == destination_entry.device_id)
        ]
        if any(issue.blocking for issue in issues):
            return _created_pair_plan(frozen, source_copy, source_is_left, issues), ()

        if frozen.mode == "master" and frozen.leader_device_id != source_entry.device_id:
            issues.append(_issue("playlist_create_wrong_direction", destination_entry.device_id, None))
            return _created_pair_plan(frozen, source_copy, source_is_left, issues), ()

        destination_location = DeviceLocation(
            device_id=destination_entry.device_id,
            raw_path=destination_ref.path,
        )
        destination_root = owning_root(destination_device, destination_location.raw_path)
        if destination_root is None or RootRole.PLAYLISTS not in destination_root.roles:
            issues.append(_issue("playlist_create_no_target", destination_entry.device_id, None))
            return _created_pair_plan(frozen, source_copy, source_is_left, issues), ()

        probe = await self._reads.probe_playlist_target(
            destination_entry,
            right_transport if source_is_left else left_transport,
            destination_location,
        )
        if probe.state is PlaylistTargetState.UNKNOWN:
            issues.append(_issue("playlist_create_incomplete", destination_entry.device_id, None))
            return _created_pair_plan(frozen, source_copy, source_is_left, issues), ()
        if probe.state is PlaylistTargetState.OCCUPIED:
            issues.append(_issue("target_collision", destination_entry.device_id, None))
            return _created_pair_plan(frozen, source_copy, source_is_left, issues), ()

        context = contexts[(source_entry.device_id.value, destination_entry.device_id.value)]
        translated: list[TrackOccurrence] = []
        try:
            for index, occurrence in enumerate(source_copy.occurrences):
                translated.append(
                    await _translate_or_project(
                        self._reads,
                        occurrence,
                        context,
                        source_digest=source_copy.catalog_digests[index],
                        projection=projection,
                        destination_device_id=destination_device.device_id,
                    )
                )
        except PlaylistTranslationError as exc:
            issues.append(_issue(getattr(exc, "code", "track_ambiguous"), None, None))
            return _created_pair_plan(frozen, source_copy, source_is_left, issues), ()

        projected = tuple(translated)
        all_locations: dict[tuple[str, str], DeviceLocation] = {}
        for occurrence in projected:
            all_locations[(occurrence.location.device_id.value, location_keys(occurrence.location).path_key)] = (
                occurrence.location
            )
        wanted = tuple(all_locations.values())
        occurrence_by_key = {
            (occurrence.location.device_id.value, location_keys(occurrence.location).path_key): occurrence
            for occurrence in projected
        }
        observed = await self._reads.observe_audio(
            destination_device, right_transport if source_is_left else left_transport, wanted
        )
        facts_by_key: dict[tuple[str, str], FileEvidence] = {}
        for location, fact in zip(wanted, observed, strict=True):
            if fact is None:
                key = (destination_device.device_id.value, location_keys(location).path_key)
                occurrence = occurrence_by_key[key]
                if projection.for_track(occurrence.track_id, destination_device.device_id) is not None:
                    continue
                issues.append(_issue("track_missing", destination_device.device_id, None))
                return _created_pair_plan(frozen, source_copy, source_is_left, issues), ()
            facts_by_key[(destination_device.device_id.value, location_keys(location).path_key)] = fact

        result, blocked = await self._dedupe_side(
            tuple(projected),
            destination_duplicates,
            destination_device,
            right_transport if source_is_left else left_transport,
            facts_by_key,
            hashing,
            issues,
            projection,
        )
        if blocked:
            return _created_pair_plan(frozen, source_copy, source_is_left, issues), ()

        try:
            output = render_m3u8(destination_device, destination_location, result.occurrences)
        except PlaylistRenderLimitError:
            issues.append(_issue("output_limit", destination_device.device_id, None))
            return _created_pair_plan(frozen, source_copy, source_is_left, issues), ()
        except UnsupportedPlaylistMetadataError:
            issues.append(_issue("unsupported_metadata", destination_device.device_id, None))
            return _created_pair_plan(frozen, source_copy, source_is_left, issues), ()
        except (DomainError, ValueError):
            issues.append(_issue("playlist_invalid", destination_device.device_id, None))
            return _created_pair_plan(frozen, source_copy, source_is_left, issues), ()

        destination_ref_snapshot = PlaylistRef(
            playlist_id=None,
            path=destination_location.raw_path,
            name=source_ref.name,
            duplicates=source_ref.duplicates,
        )
        expected = frozen.source_config
        if expected is not None and set(expected.refs) == {left_entry.device_id.value, right_entry.device_id.value}:
            link = None
        elif expected is None:
            link = CreatedPairLink(
                expected=None,
                desired=PlaylistPair(
                    id=frozen.pair_id,
                    name=source_ref.name,
                    source=PlaylistPairSource.AUTO,
                    confidence=None,
                    matched_by=PlaylistMatchKind.CREATED,
                    master=None,
                    enabled=True,
                    refs={
                        source_entry.device_id.value: source_ref,
                        destination_entry.device_id.value: destination_ref_snapshot,
                    },
                ),
            )
        else:
            link = CreatedPairLink(
                expected=expected,
                desired=replace(
                    expected,
                    refs={
                        **expected.refs,
                        destination_entry.device_id.value: destination_ref_snapshot,
                    },
                ),
            )

        write = PlaylistWrite(
            pair_id=frozen.pair_id,
            target=MissingPlaylistTarget(location=destination_location, root=destination_root),
            output_utf8=output.decode("utf-8"),
            output_sha256=hashlib.sha256(output).hexdigest(),
            entries_before=0,
            entries_after=len(result.occurrences),
            merge_removed=0,
            duplicates_removed=sum(1 for duplicate in result.duplicates if duplicate.removed),
            kind=PlaylistWriteKind.CREATE,
            link=link,
        )
        pair_plan = _created_pair_plan(
            frozen,
            source_copy,
            source_is_left,
            issues,
            duplicates=tuple(
                replace(duplicate, device_id=destination_device.device_id) for duplicate in result.duplicates
            ),
            audio_guards=tuple(self._audio_guards(result.occurrences, facts_by_key, projection)),
        )
        return pair_plan, (write,)

    async def _master_sequences(
        self,
        frozen: FrozenPlaylistPair,
        left_entry: DeviceEntry,
        right_entry: DeviceEntry,
        left_copy: PlaylistCopy,
        right_copy: PlaylistCopy,
        contexts: Mapping[tuple[str, str], TranslationContext],
        projection: CopyProjection,
    ) -> tuple[tuple[TrackOccurrence, ...], tuple[TrackOccurrence, ...]]:
        assert frozen.leader_device_id is not None
        leader_is_left = frozen.leader_device_id == left_entry.device_id
        if leader_is_left:
            source_entry, destination_entry, source_copy = left_entry, right_entry, left_copy
        else:
            source_entry, destination_entry, source_copy = right_entry, left_entry, right_copy
        context = contexts[(source_entry.device_id.value, destination_entry.device_id.value)]
        translated: list[TrackOccurrence] = []
        for index, occurrence in enumerate(source_copy.occurrences):
            translated.append(
                await _translate_or_project(
                    self._reads,
                    occurrence,
                    context,
                    source_digest=source_copy.catalog_digests[index],
                    projection=projection,
                    destination_device_id=destination_entry.device_id,
                )
            )
        follower = tuple(translated)
        return (source_copy.occurrences, follower) if leader_is_left else (follower, source_copy.occurrences)

    async def _peer_sequences(
        self,
        left_copy: PlaylistCopy,
        right_copy: PlaylistCopy,
        contexts: Mapping[tuple[str, str], TranslationContext],
        projection: CopyProjection,
    ) -> tuple[tuple[TrackOccurrence, ...], tuple[TrackOccurrence, ...]]:
        left_context = contexts[(left_copy.device.device_id.value, right_copy.device.device_id.value)]
        right_context = contexts[(right_copy.device.device_id.value, left_copy.device.device_id.value)]
        left_to_right: dict[int, TrackOccurrence] = {}
        right_to_left: dict[int, TrackOccurrence] = {}
        for index, occurrence in enumerate(left_copy.occurrences):
            left_to_right[occurrence.line] = await _translate_or_project(
                self._reads,
                occurrence,
                left_context,
                source_digest=left_copy.catalog_digests[index],
                projection=projection,
                destination_device_id=right_copy.device.device_id,
            )
        for index, occurrence in enumerate(right_copy.occurrences):
            right_to_left[occurrence.line] = await _translate_or_project(
                self._reads,
                occurrence,
                right_context,
                source_digest=right_copy.catalog_digests[index],
                projection=projection,
                destination_device_id=left_copy.device.device_id,
            )

        left_identity = [occurrence.track_id.value for occurrence in left_copy.occurrences]
        right_identities: list[str] = []
        left_to_right_ids: dict[str, set[str]] = {}
        for left_occurrence in left_copy.occurrences:
            translated = left_to_right[left_occurrence.line]
            left_to_right_ids.setdefault(left_occurrence.track_id.value, set()).add(translated.track_id.value)
        if any(len(targets) != 1 for targets in left_to_right_ids.values()):
            raise PlaylistTranslationError("contradictory cross-device identity", code="track_ambiguous")
        right_to_left_ids: dict[str, set[str]] = {}
        for right_occurrence in right_copy.occurrences:
            translated = right_to_left[right_occurrence.line]
            right_to_left_ids.setdefault(right_occurrence.track_id.value, set()).add(translated.track_id.value)
        if any(len(targets) != 1 for targets in right_to_left_ids.values()):
            raise PlaylistTranslationError("contradictory cross-device identity", code="track_ambiguous")
        shared: dict[str, set[str]] = {}
        for left_id, targets in left_to_right_ids.items():
            for target in targets:
                shared.setdefault(target, set()).add(left_id)
        for right_occurrence in right_copy.occurrences:
            mapped = shared.get(right_occurrence.track_id.value, set())
            if len(mapped) > 1:
                raise PlaylistTranslationError("contradictory cross-device identity", code="track_ambiguous")
            right_identities.append(next(iter(mapped)) if mapped else f"right:{right_occurrence.track_id.value}")

        merged_left, merged_right = merge_peer(
            left_copy.occurrences,
            right_copy.occurrences,
            left_identities=left_identity,
            right_identities=right_identities,
            left_translation=right_to_left,
            right_translation=left_to_right,
        )
        return merged_left, merged_right

    async def _dedupe_side(
        self,
        sequence: Sequence[TrackOccurrence],
        mode: DuplicateMode,
        device: Device,
        transport: BaseDevice,
        facts_by_key: Mapping[tuple[str, str], FileEvidence],
        hashing: HashingBudget,
        issues: list[Issue],
        projection: CopyProjection,
    ) -> tuple[DedupeResult, bool]:
        original = DedupeResult(occurrences=tuple(sequence), duplicates=())
        if mode == "off" or not sequence:
            return original, False
        candidates: list[DedupeCandidate] = []
        for occurrence in sequence:
            key = (occurrence.location.device_id.value, location_keys(occurrence.location).path_key)
            fact = facts_by_key.get(key)
            if fact is not None:
                size = fact.size
                digest = None
            else:
                projected = projection.for_track(occurrence.track_id, occurrence.location.device_id)
                if projected is None:
                    issues.append(_issue("track_missing", device.device_id, None))
                    return original, True
                size = projected.expected_size
                digest = projected.expected_sha256
            candidates.append(
                DedupeCandidate(
                    occurrence=occurrence,
                    path_key=key[1],
                    size=size,
                    sha256=digest,
                )
            )
        size_paths: dict[int, set[str]] = {}
        for candidate in candidates:
            size_paths.setdefault(candidate.size, set()).add(candidate.path_key)
        need_hash = {candidate.path_key for candidate in candidates if len(size_paths[candidate.size]) > 1}
        digests: dict[str, str | None] = {}
        for candidate in candidates:
            if candidate.path_key not in need_hash or candidate.sha256 is not None or candidate.path_key in digests:
                continue
            fact = facts_by_key.get((device.device_id.value, candidate.path_key))
            if fact is None:
                if mode == "remove":
                    issues.append(_issue("duplicate_unverified", device.device_id, None))
                    return original, True
                issues.append(_issue("duplicate_check_partial", device.device_id, None, blocking=False))
                digests[candidate.path_key] = None
                continue
            try:
                if fact.size > MAX_DEDUPE_FILE_BYTES:
                    raise ValueError("file exceeds the dedupe hash limit")
                digests[candidate.path_key] = await full_sha256(
                    transport,
                    device,
                    candidate.occurrence.location,
                    size=fact.size,
                    modified_at=fact.modified_at,
                    budget=hashing,
                )
            except Exception:
                if mode == "remove":
                    issues.append(_issue("duplicate_unverified", device.device_id, None))
                    return original, True
                issues.append(_issue("duplicate_check_partial", device.device_id, None, blocking=False))
                digests[candidate.path_key] = None
        prepared = tuple(
            replace(candidate, sha256=digests.get(candidate.path_key, candidate.sha256)) for candidate in candidates
        )
        return dedupe_occurrences(prepared, mode=mode), False

    @staticmethod
    def _audio_guards(
        sequence: Sequence[TrackOccurrence],
        facts_by_key: Mapping[tuple[str, str], FileEvidence],
        projection: CopyProjection,
    ) -> tuple[AudioGuard, ...]:
        guards: dict[tuple[str, str], AudioGuard] = {}
        for occurrence in sequence:
            key = (occurrence.location.device_id.value, location_keys(occurrence.location).path_key)
            fact = facts_by_key.get(key)
            if fact is not None:
                guards[key] = AudioGuard(fact=fact, track_id=occurrence.track_id)
                continue
            projected = projection.for_track(occurrence.track_id, occurrence.location.device_id)
            if projected is None:
                continue
            guards[key] = AudioGuard(
                fact=FileEvidence(
                    location=projected.target,
                    size=projected.expected_size,
                    modified_at=projected.expected_modified_at,
                    sha256=projected.expected_sha256,
                ),
                track_id=occurrence.track_id,
                projected=True,
            )
        return tuple(guards[key] for key in sorted(guards))


__all__ = [
    "MAX_DEDUPE_FILE_BYTES",
    "MAX_PLANNED_READ_BYTES",
    "PLANNING_ALGORITHM_VERSION",
    "FrozenPlaylistPair",
    "PlaylistSyncPlanner",
    "PlaylistSyncPreparation",
]
