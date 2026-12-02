"""Deletion planning for OmniDelete and direct device/DB commands.

Planning is read-only. It loads authoritative catalog rows, verifies current
file facts, inventories every managed M3U8 that can reference the targets and
seals an immutable artifact. Ambiguity blocks the whole plan instead of guessing.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from syncope.application.deletion.errors import (
    DeletionAmbiguousMatchError,
    DeletionCoverageUnprovenError,
    DeletionInvalidConfigError,
    DeletionInvalidTargetError,
    DeletionStalePlanError,
)
from syncope.application.deletion.guards import DeletionGuards
from syncope.application.deletion.m3u8 import contains_unresolvable_lines, purge_m3u8
from syncope.application.deletion.models import (
    DeletionArtifact,
    DeletionTarget,
    PlaylistGuard,
)
from syncope.application.devices.ports import (
    DeviceRegistryProtocol,
    DeviceTransportProviderProtocol,
    TransportLeaseProtocol,
)
from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.tasks import TaskId
from syncope.application.matching.service import MatchingService
from syncope.config.converters import DeletionPolicy, deletion_policy
from syncope.config.models import AppConfig
from syncope.config.pairs import DirectoryPairsConfig
from syncope.domain.devices.models import (
    DeviceId,
    DeviceKind,
    RootRole,
    is_excluded_path,
    owning_root,
    playlist_roots,
    track_roots,
)
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.playlists.models import PlaylistId
from syncope.domain.playlists.paths import validate_playlist_location
from syncope.domain.tracks.filters import TrackIdFilter, TrackQuery
from syncope.domain.tracks.models import HASH_ALGORITHM_VERSION, Track, TrackId, TrackLocationObservation
from syncope.exceptions import DomainError

if TYPE_CHECKING:
    from syncope.application.playlists.ports import PlaylistReaderFactory
    from syncope.application.playlists.sync.writer import PublisherFactory
    from syncope.application.sync.evidence import HashingBudget

_EMPTY_FINGERPRINT = hashlib.sha256(b"{}").hexdigest()


def _digest(payload: object) -> str:
    text = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _seconds(value: datetime) -> int:
    return int(value.timestamp())


def _full_digest(observation: TrackLocationObservation) -> str | None:
    digest = observation.full_hash
    if digest is None:
        return None
    if (
        digest.algorithm != "sha256"
        or digest.version != HASH_ALGORITHM_VERSION
        or digest.prefix_bytes is not None
        or digest.hashed_bytes != observation.size
    ):
        return None
    return digest.digest


def _releases_leases(method: Any) -> Any:
    """Close every acquired transport lease even when planning fails."""

    @functools.wraps(method)
    async def wrapper(self: DeletionPlanner, *args: Any, **kwargs: Any) -> Any:
        self._leases = []
        try:
            return await method(self, *args, **kwargs)
        finally:
            leases, self._leases = self._leases, []
            for lease in reversed(leases):
                with contextlib.suppress(BaseException):
                    await lease.aclose()

    return wrapper


class DeletionPlanner:
    """Build sealed artifacts from the current catalog and device facts."""

    def __init__(
        self,
        registry: DeviceRegistryProtocol,
        transports: DeviceTransportProviderProtocol,
        uow_factory: Any,
        matching: MatchingService,
        config: AppConfig,
        pairs: DirectoryPairsConfig | None,
        reader_factory: PlaylistReaderFactory | None,
        publisher_factory: PublisherFactory | None,
        *,
        audio_extensions: frozenset[str] | None = None,
        hashing: HashingBudget | None = None,
    ) -> None:
        self._registry = registry
        self._transports = transports
        self._uow_factory = uow_factory
        self._matching = matching
        self._config = config
        self._pairs = pairs
        self._reader_factory = reader_factory
        self._publisher_factory = publisher_factory
        self._audio_extensions = audio_extensions
        if hashing is None:
            from syncope.application.sync.evidence import HashingBudget

            hashing = HashingBudget()
        self._hashing = hashing
        self._policy = deletion_policy(config)
        self._leases: list[TransportLeaseProtocol] = []

    # ------------------------------------------------------------- public API

    @_releases_leases
    async def plan_omni_track(
        self,
        track_id: TrackId,
        *,
        matched_copies: str | None = None,
        matching_min_score: float | None = None,
        playlist_unsupported: str | None = None,
        allow_offline_playlists: bool = False,
    ) -> DeletionArtifact:
        policy = self._effective_policy(matched_copies, matching_min_score, playlist_unsupported)
        seed = await self._load_track(track_id)
        if seed.is_deleted:
            raise DeletionInvalidTargetError("a soft-deleted track can be removed only with DB-only deletion")
        if seed.locations is None:
            raise DeletionCoverageUnprovenError("selected track locations are unknown; run catalog scan")
        entries = self._enabled_entries()
        by_id = {entry.device_id: entry for entry in entries}
        seed_entries = [entry for entry in entries if any(loc.device_id == entry.device_id for loc in seed.locations)]
        seed_entry = (
            seed_entries[0]
            if seed_entries
            else next(
                (entry for entry in entries if entry.device is not None and track_roots(entry.device)),
                entries[0] if entries else None,
            )
        )
        if seed_entry is None and policy.matched_copies != "off":
            raise DeletionCoverageUnprovenError("OmniDelete matching requires at least one configured device")

        copy_tracks, matches, match_warnings = await self._matching_copies(seed, tuple(seed_entries), policy)
        owners_tracks = [seed, *copy_tracks]
        playlist_device_ids = {
            entry.device_id for entry in entries if entry.device is not None and playlist_roots(entry.device)
        }
        unlink_device_ids = {
            location.device_id
            for track in owners_tracks
            if track.locations is not None
            for location in track.locations
            if self._managed_device(by_id, location, track)
        }
        acquired, skipped = await self._acquire_for_plan(
            unlink_device_ids | playlist_device_ids,
            required=unlink_device_ids,
            allow_offline=allow_offline_playlists,
        )
        warnings = set(match_warnings)
        if policy.deprecated_alias:
            warnings.add("auto_purge_on_delete_deprecated")
        warnings.add("catalog_only")
        if skipped:
            warnings.add("playlist_scope_incomplete")
        guards = DeletionGuards(acquired, self._reader_factory, self._publisher_factory, hashing=self._hashing)
        unlinks: list[DeletionTarget] = []
        external = False
        for track in owners_tracks:
            track_unlinks, track_external = await self._targets_for_track(track, by_id, guards)
            unlinks.extend(track_unlinks)
            external = external or track_external
        if external:
            warnings.add("unmanaged_locations_kept")
        playlist_guards, playlist_warnings = await self._playlist_guards(
            guards,
            (device_id for device_id in playlist_device_ids if device_id in acquired),
            targets=frozenset(target.path_key for target in unlinks),
            purge=policy.playlists_purge,
            unsupported=policy.playlists_unsupported,
            allow_offline=allow_offline_playlists,
        )
        warnings.update(playlist_warnings)
        matching_fingerprint = await self._matching_fingerprint(seed_entry, policy)
        return self._artifact(
            mode="omni_track",
            selected_id=track_id.value,
            matches=matches,
            owners=tuple((track.track_id, tuple(track.locations or ())) for track in owners_tracks),
            unlinks=tuple(unlinks),
            playlists=playlist_guards,
            warnings=warnings,
            device_fingerprint=self._device_fingerprint(entries),
            matching_fingerprint=matching_fingerprint,
            deletion_fingerprint=self._deletion_fingerprint(policy, allow_offline_playlists),
        )

    @_releases_leases
    async def plan_track_device(
        self,
        track_id: TrackId,
        device_id: DeviceId,
        raw_path: str | None,
    ) -> DeletionArtifact:
        track = await self._load_track(track_id)
        if track.is_deleted:
            raise DeletionInvalidTargetError("a soft-deleted track cannot use device-only deletion")
        entry = self._registry.get(device_id)
        if not entry.enabled or entry.device is None:
            raise DeletionInvalidTargetError(f"device {device_id.value!r} is not runnable")
        if track.locations is None:
            raise DeletionCoverageUnprovenError("selected track locations are unknown; run catalog scan")
        candidates = [location for location in track.locations if location.device_id == device_id]
        if raw_path is not None:
            try:
                wanted = location_keys(DeviceLocation(device_id, raw_path)).path_key
            except DomainError as exc:
                raise DeletionInvalidTargetError("invalid device path") from exc
            candidates = [location for location in candidates if location_keys(location).path_key == wanted]
        if len(candidates) != 1:
            raise DeletionInvalidTargetError("the selected track has no single matching location on the device")
        selected = candidates[0]
        acquired, _skipped = await self._acquire_for_plan({device_id}, required={device_id}, allow_offline=False)
        guards = DeletionGuards(acquired, self._reader_factory, self._publisher_factory, hashing=self._hashing)
        unlinks, external = await self._targets_for_track(track, {entry.device_id: entry}, guards, only={selected})
        selected_target = next(
            (
                target
                for target in unlinks
                if location_keys(target.location).path_key == location_keys(selected).path_key
            ),
            None,
        )
        if selected_target is None:
            raise DeletionCoverageUnprovenError("selected device location is not a managed track file")
        playlist_guards, playlist_warnings = await self._playlist_guards(
            guards,
            (device_id,),
            targets=frozenset({location_keys(selected).path_key}),
            purge=True,
            unsupported="block",
            allow_offline=False,
        )
        warnings = {"catalog_unchanged", *playlist_warnings}
        if external:
            warnings.add("unmanaged_locations_kept")
        return self._artifact(
            mode="track_device",
            selected_id=track_id.value,
            matches=(),
            owners=((track.track_id, tuple(track.locations or ())),),
            unlinks=(selected_target,),
            playlists=playlist_guards,
            warnings=warnings,
            device_fingerprint=self._device_fingerprint((entry,)),
            matching_fingerprint=None,
            deletion_fingerprint=_EMPTY_FINGERPRINT,
        )

    @_releases_leases
    async def plan_playlist_device(self, playlist_id: PlaylistId) -> DeletionArtifact:
        async with self._uow_factory() as uow:
            details = await uow.playlist_reads.get_details(playlist_id)
        if details is None:
            raise DeletionInvalidTargetError(f"unknown playlist id: {playlist_id.value!r}")
        header = details.header
        location = DeviceLocation(header.device_id, header.raw_path)
        entry = self._registry.get(header.device_id)
        if not entry.enabled or entry.device is None:
            raise DeletionInvalidTargetError(f"device {header.device_id.value!r} is not runnable")
        try:
            validate_playlist_location(entry.device, location)
        except DomainError as exc:
            raise DeletionInvalidTargetError("playlist location is not managed") from exc
        acquired, _skipped = await self._acquire_for_plan(
            {header.device_id}, required={header.device_id}, allow_offline=False
        )
        guards = DeletionGuards(acquired, self._reader_factory, self._publisher_factory, hashing=self._hashing)
        current = (await guards.observe(header.device_id, (location,)))[0]
        if current is None:
            target = DeletionTarget(location=location, expected=None)
        else:
            target, _data = await guards.read_guard(header.device_id, location)
        return self._artifact(
            mode="playlist_device",
            selected_id=playlist_id.value,
            matches=(),
            owners=(),
            unlinks=(target,),
            playlists=(),
            warnings={"pair_unchanged"},
            device_fingerprint=self._device_fingerprint((entry,)),
            matching_fingerprint=None,
            deletion_fingerprint=_EMPTY_FINGERPRINT,
        )

    # -------------------------------------------------------------- internals

    def _effective_policy(
        self,
        matched_copies: str | None,
        matching_min_score: float | None,
        playlist_unsupported: str | None,
    ) -> DeletionPolicy:
        copies = self._policy.matched_copies if matched_copies is None else matched_copies
        minimum = self._policy.matching_min_score if matching_min_score is None else matching_min_score
        unsupported = self._policy.playlists_unsupported if playlist_unsupported is None else playlist_unsupported
        if copies not in ("off", "accepted", "sha256"):
            raise DeletionInvalidTargetError("deletion matched_copies mode is invalid")
        if unsupported not in ("block", "preserve"):
            raise DeletionInvalidTargetError("deletion playlist unsupported mode is invalid")
        accept = self._config.matching.accept_score
        if minimum is not None and accept is not None and minimum < accept:
            raise DeletionInvalidConfigError("matching_min_score must not be lower than matching.accept_score")
        return DeletionPolicy(
            matched_copies=copies,
            matching_min_score=minimum,
            playlists_purge=self._policy.playlists_purge,
            playlists_unsupported=unsupported,
            deprecated_alias=self._policy.deprecated_alias,
        )

    def _enabled_entries(self) -> tuple[DeviceEntry, ...]:
        entries = tuple(entry for entry in self._registry.list() if entry.enabled and entry.device is not None)
        if len({entry.device_id for entry in entries}) != len(entries):
            raise DeletionCoverageUnprovenError("device registry contains duplicate ids")
        return entries

    async def _load_track(self, track_id: TrackId) -> Track:
        async with self._uow_factory() as uow:
            tracks = await uow.tracks.find(TrackQuery(filters=(TrackIdFilter(track_id),)))
        for track in tracks.tracks:
            if track.track_id == track_id:
                return cast(Track, track)
        raise DeletionInvalidTargetError(f"unknown track id: {track_id.value!r}")

    async def _matching_copies(
        self,
        seed: Track,
        seed_entries: tuple[DeviceEntry, ...],
        policy: DeletionPolicy,
    ) -> tuple[tuple[Track, ...], tuple[tuple[str, str], ...], set[str]]:
        if policy.matched_copies == "off" or seed.locations is None or not seed.locations:
            return (), (), set()
        entries = self._enabled_entries()
        accepted_ids: set[str] = set()
        instructions: dict[str, int] = {}
        warnings: set[str] = set()
        seed_digest = self._seed_digest(seed) if policy.matched_copies == "sha256" else None
        if policy.matched_copies == "sha256" and seed_digest is None:
            warnings.add("matching_sha256_unavailable")
        for seed_entry in seed_entries:
            for other in entries:
                if other.device_id == seed_entry.device_id:
                    continue
                if other.device is None or not track_roots(other.device):
                    continue
                try:
                    preparation = self._matching.prepare(seed_entry, other, None)
                    outcome = await self._matching.execute(
                        preparation,
                        task_id=TaskId("deletion-plan"),
                        on_progress=lambda _progress: None,
                        is_stopping=lambda: False,
                    )
                except Exception as exc:
                    raise DeletionAmbiguousMatchError("matching failed while planning deletion") from exc
                candidates = [
                    candidate
                    for candidate in outcome.accepted
                    if candidate.local_track_id == seed.track_id
                    and candidate.remote_track_id != seed.track_id
                    and (policy.matching_min_score is None or candidate.weighted_score >= policy.matching_min_score)
                ]
                if len(candidates) > 1:
                    raise DeletionAmbiguousMatchError("the selected track has several accepted copies on one device")
                for candidate in candidates:
                    remote_id = candidate.remote_track_id.value
                    accepted_ids.add(remote_id)
                    instructions[remote_id] = instructions.get(remote_id, 0) + 1
        if any(count > 1 for count in instructions.values()):
            raise DeletionAmbiguousMatchError("accepted matching candidates are not one-to-one")
        if accepted_ids:
            copy_tracks = await self._load_tracks(tuple(TrackId(value) for value in sorted(accepted_ids)))
        else:
            copy_tracks = ()
        by_id = {track.track_id.value: track for track in copy_tracks}
        seed_devices = {location.device_id for location in seed.locations}
        claimed_devices: dict[DeviceId, str] = {}
        promoted: list[Track] = []
        matches: list[tuple[str, str]] = []
        for remote_id in sorted(accepted_ids):
            copy = by_id.get(remote_id)
            if copy is None or copy.is_deleted or copy.locations is None:
                raise DeletionAmbiguousMatchError(f"accepted copy {remote_id!r} is not a usable catalog track")
            copy_devices = {location.device_id for location in copy.locations}
            if copy_devices & seed_devices:
                raise DeletionAmbiguousMatchError(
                    "a matched copy claims a device where the selected track already exists"
                )
            for device_id in copy_devices:
                owner = claimed_devices.get(device_id)
                if owner is not None and owner != remote_id:
                    raise DeletionAmbiguousMatchError("two matched copies claim the same device")
                claimed_devices[device_id] = remote_id
            if policy.matched_copies == "sha256":
                if seed_digest is None:
                    continue
                copy_digest = self._seed_digest(copy, strict=False)
                if copy_digest is None:
                    warnings.add("matching_sha256_unavailable")
                    continue
                if seed_digest is None or copy_digest != seed_digest:
                    warnings.add("matching_sha256_mismatch")
                    continue
            promoted.append(copy)
            matches.append((seed.track_id.value, remote_id))
        return tuple(promoted), tuple(matches), warnings

    async def _load_tracks(self, track_ids: Sequence[TrackId]) -> tuple[Track, ...]:
        result: list[Track] = []
        for track_id in track_ids:
            result.append(await self._load_track(track_id))
        return tuple(result)

    @staticmethod
    def _seed_digest(track: Track, *, strict: bool = True) -> str | None:
        digests = {digest for observation in track.observations if (digest := _full_digest(observation)) is not None}
        if len(digests) > 1:
            if not strict:
                return None
            raise DeletionAmbiguousMatchError("track locations disagree on their full SHA-256")
        return next(iter(digests), None)

    def device_fingerprint_for(self, artifact: DeletionArtifact) -> str:
        if artifact.mode == "omni_track":
            return self._device_fingerprint(self._enabled_entries())
        if artifact.mode == "track_device":
            device_id = artifact.unlinks[0].location.device_id
            return self._device_fingerprint((self._registry.get(device_id),))
        return self._device_fingerprint((self._registry.get(artifact.unlinks[0].location.device_id),))

    def deletion_fingerprint_for(
        self,
        matched_copies: str,
        matching_min_score: float | None,
        playlists_purge: bool,
        playlists_unsupported: str,
        allow_offline: bool,
    ) -> str:
        policy = DeletionPolicy(
            matched_copies=matched_copies,
            matching_min_score=matching_min_score,
            playlists_purge=playlists_purge,
            playlists_unsupported=playlists_unsupported,
            deprecated_alias=False,
        )
        return self._deletion_fingerprint(policy, allow_offline)

    async def matching_fingerprint_for(
        self,
        artifact: DeletionArtifact,
        matched_copies: str,
        matching_min_score: float | None,
    ) -> str | None:
        if matched_copies == "off":
            return None
        seed = await self._load_track(TrackId(artifact.selected_id))
        entries = self._enabled_entries()
        seed_entries = [
            entry
            for entry in entries
            if seed.locations is not None and any(location.device_id == entry.device_id for location in seed.locations)
        ]
        if not seed_entries:
            return None
        policy = DeletionPolicy(
            matched_copies=matched_copies,
            matching_min_score=matching_min_score,
            playlists_purge=True,
            playlists_unsupported="block",
            deprecated_alias=False,
        )
        return await self._matching_fingerprint(seed_entries[0], policy)

    @staticmethod
    def _managed_device(
        by_id: dict[DeviceId, DeviceEntry],
        location: DeviceLocation,
        track: Track,
    ) -> bool:
        del track
        entry = by_id.get(location.device_id)
        if entry is None or entry.device is None:
            return False
        device = entry.device
        root = owning_root(device, location.raw_path)
        return bool(
            root is not None and RootRole.TRACKS in root.roles and not is_excluded_path(device, location.raw_path)
        )

    async def _targets_for_track(
        self,
        track: Track,
        by_id: dict[DeviceId, DeviceEntry],
        guards: DeletionGuards,
        *,
        only: set[DeviceLocation] | None = None,
    ) -> tuple[list[DeletionTarget], bool]:
        targets: list[DeletionTarget] = []
        external = False
        observations = {observation.location: observation for observation in track.observations}
        for location in sorted(track.locations or (), key=_location_key):
            entry = by_id.get(location.device_id)
            device = entry.device if entry is not None else None
            if device is None:
                external = True
                continue
            root = owning_root(device, location.raw_path)
            if root is None or RootRole.TRACKS not in root.roles or is_excluded_path(device, location.raw_path):
                external = True
                continue
            if only is not None and location not in only:
                continue
            current = (await guards.observe(location.device_id, (location,)))[0]
            if current is None:
                targets.append(DeletionTarget(location, None))
                continue
            observation = observations.get(location)
            if observation is None:
                raise DeletionCoverageUnprovenError(
                    f"catalog has no observation for {location.raw_path!r}; run catalog scan"
                )
            same_time = (
                current.modified_at == observation.modified_at
                if device.kind is DeviceKind.WINDOWS
                else _seconds(current.modified_at) == _seconds(observation.modified_at)
            )
            if current.size != observation.size or not same_time:
                raise DeletionStalePlanError(f"file facts changed since catalog observation: {location.raw_path!r}")
            digest = _full_digest(observation)
            if digest is not None:
                from syncope.application.sync.evidence import full_sha256

                try:
                    actual = await full_sha256(
                        guards.transport(location.device_id),
                        device,
                        location,
                        size=current.size,
                        modified_at=current.modified_at,
                        budget=self._hashing,
                    )
                except Exception as exc:
                    raise DeletionStalePlanError(f"cannot verify full content: {location.raw_path!r}") from exc
                if actual != digest:
                    raise DeletionStalePlanError(
                        f"file content changed since catalog observation: {location.raw_path!r}"
                    )
            targets.append(
                DeletionTarget(
                    location=location,
                    expected=FilePrecondition(size=current.size, modified_at=current.modified_at),
                    sha256=digest,
                )
            )
        return targets, external

    async def _playlist_guards(
        self,
        guards: DeletionGuards,
        device_ids: Iterable[DeviceId],
        *,
        targets: frozenset[str],
        purge: bool,
        unsupported: str,
        allow_offline: bool,
    ) -> tuple[tuple[PlaylistGuard, ...], set[str]]:
        warnings: set[str] = set()
        if not purge:
            warnings.add("m3u8_purge_disabled")
            return (), warnings
        records: list[PlaylistGuard] = []
        for device_id in sorted(device_ids, key=lambda item: item.value):
            inventory = await guards.inventory(device_id, allow_offline=allow_offline)
            warnings.update(inventory.warnings)
            for location in inventory.locations:
                original, data = await guards.read_guard(device_id, location)
                output, removed = purge_m3u8(
                    data,
                    device=guards.descriptor(device_id),
                    playlist=location,
                    targets=targets,
                    unsupported=unsupported,  # type: ignore[arg-type]
                )
                if unsupported == "preserve" and contains_unresolvable_lines(
                    data,
                    device=guards.descriptor(device_id),
                    playlist=location,
                ):
                    warnings.add("unsupported_lines_preserved")
                if output is not None and not await guards.supports_rewrite(device_id, location):
                    raise DeletionCoverageUnprovenError(f"playlist publisher cannot rewrite {location.raw_path!r}")
                records.append(
                    PlaylistGuard(
                        original=original,
                        output=output,
                        removed_lines=removed,
                    )
                )
        return tuple(records), warnings

    async def _matching_fingerprint(self, seed_entry: DeviceEntry | None, policy: DeletionPolicy) -> str | None:
        if policy.matched_copies == "off":
            return None
        entries = self._enabled_entries()
        other = next(
            (entry for entry in entries if seed_entry is None or entry.device_id != seed_entry.device_id),
            None,
        )
        if other is not None and seed_entry is not None:
            try:
                preparation = self._matching.prepare(seed_entry, other, None)
                policy_fingerprint = preparation.policy.fingerprint
            except Exception:
                policy_fingerprint = ""
        else:
            builder = getattr(self._matching, "_build_policy", None)
            policy_fingerprint = builder().fingerprint if callable(builder) else ""
        return _digest(
            {
                "matching_policy": policy_fingerprint,
                "matching_min_score": policy.matching_min_score,
            }
        )

    def _deletion_fingerprint(self, policy: DeletionPolicy, allow_offline: bool) -> str:
        return _digest(
            {
                "matched_copies": policy.matched_copies,
                "matching_min_score": policy.matching_min_score,
                "playlists.purge": policy.playlists_purge,
                "playlists.unsupported": policy.playlists_unsupported,
                "allow_offline": allow_offline,
            }
        )

    def _device_fingerprint(self, entries: Sequence[DeviceEntry]) -> str:
        payload = []
        for entry in sorted(entries, key=lambda item: item.device_id.value):
            device = entry.device
            roots = device.roots if device is not None else entry.roots
            excluded = device.excluded if device is not None else entry.excluded
            adb = entry.options.adb
            payload.append(
                {
                    "id": entry.device_id.value,
                    "kind": entry.kind.value,
                    "serial": entry.serial,
                    "adb_host": None if adb is None else adb.host,
                    "adb_port": None if adb is None else adb.port,
                    "roots": [
                        {"slot": root.slot, "raw": root.raw, "roles": sorted(role.value for role in root.roles)}
                        for root in sorted(roots, key=lambda item: (item.slot, item.raw))
                    ],
                    "excluded": sorted(root.raw for root in excluded),
                }
            )
        return _digest(payload)

    async def _acquire_for_plan(
        self,
        device_ids: set[DeviceId],
        *,
        required: set[DeviceId],
        allow_offline: bool,
    ) -> tuple[dict[DeviceId, tuple[DeviceEntry, BaseDevice]], set[DeviceId]]:
        acquired: dict[DeviceId, tuple[DeviceEntry, BaseDevice]] = {}
        skipped: set[DeviceId] = set()
        for device_id in sorted(device_ids, key=lambda item: item.value):
            try:
                entry = self._registry.get(device_id)
                if not entry.enabled or entry.device is None:
                    raise DeletionCoverageUnprovenError(f"device {device_id.value!r} is not runnable")
                reason = self._transports.unavailable_reason(entry)
                if reason is not None:
                    raise DeletionCoverageUnprovenError(f"device {device_id.value!r} is unavailable: {reason}")
                lease = await self._transports.acquire(entry)
            except Exception:
                if device_id not in required and allow_offline:
                    skipped.add(device_id)
                    continue
                raise
            self._leases.append(lease)
            acquired[device_id] = (entry, lease.device)
        return acquired, skipped

    @staticmethod
    def _artifact(
        *,
        mode: str,
        selected_id: str,
        matches: tuple[tuple[str, str], ...],
        owners: tuple[tuple[TrackId, tuple[DeviceLocation, ...]], ...],
        unlinks: tuple[DeletionTarget, ...],
        playlists: tuple[PlaylistGuard, ...],
        warnings: Iterable[str],
        device_fingerprint: str,
        matching_fingerprint: str | None,
        deletion_fingerprint: str,
    ) -> DeletionArtifact:
        return DeletionArtifact(
            plan_id=uuid4().hex,
            mode=mode,  # type: ignore[arg-type]
            selected_id=selected_id,
            device_fingerprint=device_fingerprint,
            matching_fingerprint=matching_fingerprint,
            deletion_fingerprint=deletion_fingerprint,
            matches=matches,
            owners=owners,
            unlinks=unlinks,
            playlists=playlists,
            warnings=tuple(sorted(set(warnings))),
        )


def _location_key(location: DeviceLocation) -> tuple[str, str]:
    return location.device_id.value, location_keys(location).path_key


__all__ = ["_EMPTY_FINGERPRINT", "DeletionPlanner"]
