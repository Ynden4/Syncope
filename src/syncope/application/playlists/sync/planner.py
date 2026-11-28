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
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from uuid import uuid4

from syncope.application.devices.ports import DeviceRegistryProtocol, DeviceTransportProviderProtocol
from syncope.application.dto.devices import DeviceEntry
from syncope.application.errors import DeviceDisabledError, InvalidRequestError
from syncope.application.matching.service import MatchingService
from syncope.application.playlists.sync.discovery import DiscoveryLimitError
from syncope.application.playlists.sync.merge import (
    DedupeCandidate,
    DedupeResult,
    MergeTranslationError,
    dedupe_occurrences,
    merge_peer,
)
from syncope.application.playlists.sync.models import (
    AudioGuard,
    DuplicateMode,
    DuplicateOccurrence,
    FrozenPairPlan,
    FrozenPlaylistPlan,
    Issue,
    PairMode,
    PlaylistPlanLimitError,
    PlaylistWrite,
    TrackOccurrence,
)
from syncope.application.playlists.sync.reads import (
    PlaylistCopy,
    PlaylistCopyMissingError,
    PlaylistCopyUnresolvedError,
    PlaylistReadBudget,
    PlaylistSyncReadError,
    PlaylistSyncReads,
    PlaylistTranslationError,
    TranslationContext,
)
from syncope.application.sync.evidence import HashingBudget, full_sha256
from syncope.config.defaults import MASTER_BIDIRECTIONAL
from syncope.config.models import AppConfig
from syncope.config.pairs import (
    PlaylistPairConfig,
    PlaylistPairsConfig,
    PlaylistRefConfig,
    infer_device_kind,
)
from syncope.domain.devices.models import Device, DeviceId
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.playlists.models import PlaylistFormat, PlaylistId
from syncope.domain.playlists.paths import resolve_playlist_entry, validate_playlist_location
from syncope.domain.playlists.render import (
    PlaylistRenderLimitError,
    UnsupportedPlaylistMetadataError,
    render_m3u8,
)
from syncope.domain.sync.models import FileEvidence
from syncope.exceptions import DomainError

PLANNING_ALGORITHM_VERSION = 1
MAX_PLANNED_READ_BYTES = 64 * 1024 * 1024
MAX_DEDUPE_FILE_BYTES = 512 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class FrozenPlaylistPair:
    """One selected pair with frozen mode, refs and prepare-time issues."""

    pair_id: str
    mode: PairMode
    leader_device_id: DeviceId | None
    left_ref: PlaylistRefConfig
    right_ref: PlaylistRefConfig
    left_duplicates: DuplicateMode
    right_duplicates: DuplicateMode
    issues: tuple[Issue, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.pair_id, str) or not self.pair_id.strip():
            raise InvalidRequestError("playlist pair id must be a non-empty string")
        if self.mode not in ("master", "bidirectional"):
            raise InvalidRequestError("playlist pair mode is unknown")
        if self.mode == "master" and self.leader_device_id is None:
            raise InvalidRequestError("a master playlist pair requires a leader device")
        if self.mode == "bidirectional" and self.leader_device_id is not None:
            raise InvalidRequestError("a bidirectional playlist pair has no leader device")
        object.__setattr__(self, "issues", tuple(self.issues))


@dataclass(frozen=True, slots=True)
class PlaylistSyncPreparation:
    """Validated request and immutable plan scope, before any device I/O."""

    left_entry: DeviceEntry
    right_entry: DeviceEntry
    pairs: tuple[FrozenPlaylistPair, ...]
    requested_pair_id: str | None
    config_fingerprint: str
    algorithm_version: int = PLANNING_ALGORITHM_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "pairs", tuple(self.pairs))
        if self.left_entry.device_id == self.right_entry.device_id:
            raise InvalidRequestError("a playlist plan requires two different devices")
        if self.requested_pair_id is not None and self.requested_pair_id not in {pair.pair_id for pair in self.pairs}:
            raise InvalidRequestError("requested playlist pair is absent from the scope")


class PlaylistSyncPlanner:
    """Freeze a request, then read, merge and seal one playlist sync plan."""

    def __init__(
        self,
        reads: PlaylistSyncReads,
        registry: DeviceRegistryProtocol,
        provider: DeviceTransportProviderProtocol,
        config: AppConfig,
        pairs: PlaylistPairsConfig,
        *,
        matching: MatchingService | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        plan_id_factory: Callable[[], str] = lambda: uuid4().hex,
    ) -> None:
        self._reads = reads
        self._registry = registry
        self._provider = provider
        self._config = config
        self._pairs = pairs
        self._matching = matching
        self._clock = clock
        self._plan_id_factory = plan_id_factory

    # ----------------------------------------------------------------- prepare

    async def prepare(
        self,
        left: DeviceId,
        right: DeviceId,
        pair_id: str | None,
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
        if self._config.playlists.format is not PlaylistFormat.M3U8:
            raise InvalidRequestError("playlist sync requires the m3u8 playlist format")
        if PlaylistFormat.M3U8 not in self._config.library.playlist_extensions:
            raise InvalidRequestError("playlist sync requires m3u8 to be enabled")

        selected: list[FrozenPlaylistPair] = []
        if pair_id is not None:
            pair = next((item for item in self._pairs.pairs if item.id == pair_id), None)
            if pair is None:
                raise InvalidRequestError(f"unknown playlist pair id: {pair_id!r}")
            if not pair.enabled:
                raise InvalidRequestError(f"playlist pair {pair_id!r} is disabled")
            if set(pair.refs) != {left.value, right.value}:
                raise InvalidRequestError(f"playlist pair {pair_id!r} does not match the selected devices")
            selected.append(await self._freeze_pair(pair, left_entry, right_entry, strict=True))
        else:
            for pair in sorted(self._pairs.pairs, key=lambda item: item.id):
                if not pair.enabled or set(pair.refs) != {left.value, right.value}:
                    continue
                selected.append(await self._freeze_pair(pair, left_entry, right_entry, strict=False))

        selected = self._freeze_collisions(selected, left_entry, right_entry)
        fingerprint = self._fingerprint(left_entry, right_entry, tuple(selected), pair_id)
        return PlaylistSyncPreparation(
            left_entry=left_entry,
            right_entry=right_entry,
            pairs=tuple(selected),
            requested_pair_id=pair_id,
            config_fingerprint=fingerprint,
        )

    async def _freeze_pair(
        self,
        pair: PlaylistPairConfig,
        left_entry: DeviceEntry,
        right_entry: DeviceEntry,
        *,
        strict: bool,
    ) -> FrozenPlaylistPair:
        issues: list[Issue] = []
        left_ref = pair.refs[left_entry.device_id.value]
        right_ref = pair.refs[right_entry.device_id.value]
        unsupported = False
        for ref, entry in ((left_ref, left_entry), (right_ref, right_entry)):
            if infer_device_kind(ref.path) is not entry.kind or not ref.path.lower().endswith(".m3u8"):
                issues.append(_issue("playlist_ref_mismatch", entry.device_id, None))
                unsupported = True
        if unsupported and strict:
            raise InvalidRequestError(f"playlist pair {pair.id!r} has unsupported references")

        leader: DeviceId | None = None
        if pair.master is not None:
            candidate: str | None = pair.master
        elif self._config.devices.master == MASTER_BIDIRECTIONAL:
            candidate = None
        else:
            candidate = self._config.devices.master
        if candidate is None:
            leader = None
        elif candidate in (left_entry.device_id.value, right_entry.device_id.value):
            leader = DeviceId(candidate)
        else:
            issues.append(_issue("leader_out_of_scope", None, None))
        mode: PairMode = "bidirectional" if leader is None else "master"

        for ref, entry in ((left_ref, left_entry), (right_ref, right_entry)):
            if entry.device is None:
                issues.append(_issue("playlist_ref_mismatch", entry.device_id, None))
                unsupported = True
                continue
            try:
                location = DeviceLocation(device_id=entry.device_id, raw_path=ref.path)
                validate_playlist_location(entry.device, location)
                resolved = resolve_playlist_entry(ref.path, device=entry.device, playlist_location=location)
            except DomainError:
                issues.append(_issue("playlist_ref_mismatch", entry.device_id, None))
                unsupported = True
                continue
            canonical_ref = PlaylistRefConfig(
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
                        header_resolved = resolve_playlist_entry(
                            header.raw_path,
                            device=entry.device,
                            playlist_location=location,
                        )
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

        return FrozenPlaylistPair(
            pair_id=pair.id,
            mode=mode,
            leader_device_id=leader,
            left_ref=left_ref,
            right_ref=right_ref,
            left_duplicates=left_ref.duplicates or self._config.playlists.duplicates,
            right_duplicates=right_ref.duplicates or self._config.playlists.duplicates,
            issues=tuple(sorted(issues, key=_issue_sort_key)),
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
                if entry.device is None:
                    continue
                try:
                    location = DeviceLocation(device_id=entry.device_id, raw_path=ref.path)
                    resolved = resolve_playlist_entry(ref.path, device=entry.device, playlist_location=location)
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
                "master": self._config.devices.master,
                "duplicates": self._config.playlists.duplicates,
                "playlist_extensions": sorted(
                    extension.value for extension in self._config.library.playlist_extensions
                ),
                "audio_extensions": sorted(extension.value for extension in self._config.library.audio_extensions),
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
            "matching": self._config.matching.model_dump(mode="json"),
        }
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    # -------------------------------------------------------------------- plan

    async def plan(self, preparation: PlaylistSyncPreparation) -> FrozenPlaylistPlan:
        """Read both sides, merge, dedupe, render and seal the plan."""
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
            for frozen in preparation.pairs:
                pair_plan, pair_writes = await self._plan_pair(
                    frozen,
                    preparation,
                    left_lease.device,
                    right_lease.device,
                    contexts,
                    budget,
                    hashing,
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
        )

    async def _plan_pair(
        self,
        frozen: FrozenPlaylistPair,
        preparation: PlaylistSyncPreparation,
        left_transport: BaseDevice,
        right_transport: BaseDevice,
        contexts: Mapping[tuple[str, str], TranslationContext],
        budget: PlaylistReadBudget,
        hashing: HashingBudget,
    ) -> tuple[FrozenPairPlan, tuple[PlaylistWrite, ...]]:
        left_entry = preparation.left_entry
        right_entry = preparation.right_entry
        assert left_entry.device is not None and right_entry.device is not None
        issues = list(frozen.issues)
        left_location = DeviceLocation(device_id=left_entry.device_id, raw_path=frozen.left_ref.path)
        right_location = DeviceLocation(device_id=right_entry.device_id, raw_path=frozen.right_ref.path)
        left_copy = await self._read_side(left_entry, left_transport, left_location, budget, issues)
        right_copy = await self._read_side(right_entry, right_transport, right_location, budget, issues)
        if left_copy is None or right_copy is None:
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
                )
            else:
                translated_left, translated_right = await self._peer_sequences(
                    left_copy,
                    right_copy,
                    contexts,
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
        for device, transport in ((left_entry.device, left_transport), (right_entry.device, right_transport)):
            wanted = tuple(
                location for (device_id, _), location in all_locations.items() if device_id == device.device_id.value
            )
            observed = await self._reads.observe_audio(device, transport, wanted)
            for location, fact in zip(wanted, observed, strict=True):
                if fact is None:
                    issues.append(_issue("track_missing", device.device_id, None))
                    blocked = True
                    continue
                facts_by_key[(device.device_id.value, location_keys(location).path_key)] = fact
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
                if _same_sequence(copy.occurrences, final):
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
                merge_removed = _merge_removed(copy.occurrences, pre_dedupe)
                duplicates_removed = sum(
                    1 for duplicate in pair_duplicates if duplicate.removed and duplicate.device_id == device.device_id
                )
                pair_writes.append(
                    PlaylistWrite(
                        pair_id=frozen.pair_id,
                        target=copy.evidence,
                        output_utf8=text,
                        output_sha256=hashlib.sha256(output).hexdigest(),
                        entries_before=len(copy.occurrences),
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
                        *self._audio_guards(final_left, facts_by_key),
                        *self._audio_guards(final_right, facts_by_key),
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
    ) -> PlaylistCopy | None:
        try:
            return await self._reads.read_copy(entry, transport, location, budget=budget)
        except PlaylistCopyMissingError:
            issues.append(_issue("playlist_missing", entry.device_id, None))
        except PlaylistCopyUnresolvedError as exc:
            issues.append(_issue("entry_unresolved", entry.device_id, exc.line))
        except PlaylistSyncReadError:
            issues.append(_issue("playlist_invalid", entry.device_id, None))
        except DomainError:
            issues.append(_issue("playlist_invalid", entry.device_id, None))
        return None

    async def _master_sequences(
        self,
        frozen: FrozenPlaylistPair,
        left_entry: DeviceEntry,
        right_entry: DeviceEntry,
        left_copy: PlaylistCopy,
        right_copy: PlaylistCopy,
        contexts: Mapping[tuple[str, str], TranslationContext],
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
                await self._reads.translate_occurrence(
                    occurrence,
                    context,
                    source_digest=source_copy.catalog_digests[index],
                )
            )
        follower = tuple(translated)
        return (source_copy.occurrences, follower) if leader_is_left else (follower, source_copy.occurrences)

    async def _peer_sequences(
        self,
        left_copy: PlaylistCopy,
        right_copy: PlaylistCopy,
        contexts: Mapping[tuple[str, str], TranslationContext],
    ) -> tuple[tuple[TrackOccurrence, ...], tuple[TrackOccurrence, ...]]:
        left_context = contexts[(left_copy.device.device_id.value, right_copy.device.device_id.value)]
        right_context = contexts[(right_copy.device.device_id.value, left_copy.device.device_id.value)]
        left_to_right: dict[int, TrackOccurrence] = {}
        right_to_left: dict[int, TrackOccurrence] = {}
        for index, occurrence in enumerate(left_copy.occurrences):
            left_to_right[occurrence.line] = await self._reads.translate_occurrence(
                occurrence,
                left_context,
                source_digest=left_copy.catalog_digests[index],
            )
        for index, occurrence in enumerate(right_copy.occurrences):
            right_to_left[occurrence.line] = await self._reads.translate_occurrence(
                occurrence,
                right_context,
                source_digest=right_copy.catalog_digests[index],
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
    ) -> tuple[DedupeResult, bool]:
        original = DedupeResult(occurrences=tuple(sequence), duplicates=())
        if mode == "off" or not sequence:
            return original, False
        candidates: list[DedupeCandidate] = []
        for occurrence in sequence:
            key = (occurrence.location.device_id.value, location_keys(occurrence.location).path_key)
            fact = facts_by_key.get(key)
            if fact is None:
                issues.append(_issue("track_missing", device.device_id, None))
                return original, True
            candidates.append(
                DedupeCandidate(
                    occurrence=occurrence,
                    path_key=key[1],
                    size=fact.size,
                    sha256=None,
                )
            )
        size_paths: dict[int, set[str]] = {}
        for candidate in candidates:
            size_paths.setdefault(candidate.size, set()).add(candidate.path_key)
        need_hash = {candidate.path_key for candidate in candidates if len(size_paths[candidate.size]) > 1}
        digests: dict[str, str | None] = {}
        for candidate in candidates:
            if candidate.path_key not in need_hash or candidate.path_key in digests:
                continue
            fact = facts_by_key[(device.device_id.value, candidate.path_key)]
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
        prepared = tuple(replace(candidate, sha256=digests.get(candidate.path_key)) for candidate in candidates)
        return dedupe_occurrences(prepared, mode=mode), False

    @staticmethod
    def _audio_guards(
        sequence: Sequence[TrackOccurrence],
        facts_by_key: Mapping[tuple[str, str], FileEvidence],
    ) -> tuple[AudioGuard, ...]:
        guards: dict[tuple[str, str], AudioGuard] = {}
        for occurrence in sequence:
            key = (occurrence.location.device_id.value, location_keys(occurrence.location).path_key)
            fact = facts_by_key.get(key)
            if fact is None:
                continue
            guards[key] = AudioGuard(fact=fact, track_id=occurrence.track_id)
        return tuple(guards[key] for key in sorted(guards))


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
        "roots": [(root.slot, root.raw) for root in entry.roots],
        "excluded": [(root.slot, root.raw) for root in entry.excluded],
        "target_root": None if entry.target_root is None else [entry.target_root.slot, entry.target_root.raw],
    }


def _ref_payload(ref: PlaylistRefConfig) -> dict[str, object]:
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


__all__ = [
    "MAX_DEDUPE_FILE_BYTES",
    "MAX_PLANNED_READ_BYTES",
    "PLANNING_ALGORITHM_VERSION",
    "FrozenPlaylistPair",
    "PlaylistPlanLimitError",
    "PlaylistSyncPlanner",
    "PlaylistSyncPreparation",
]
