"""Scoped snapshot loading, rule orchestration and weighted score aggregation."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from math import fsum

from syncope.application.dto.devices import DeviceEntry
from syncope.application.dto.tasks import MatchingTaskContext, MatchingTaskProgress, TaskId
from syncope.application.errors import InvalidRequestError
from syncope.application.matching.builtin_rules import build_rules
from syncope.application.matching.errors import MatchingLimitExceededError
from syncope.application.matching.fingerprint import policy_fingerprint, scope_fingerprint
from syncope.application.matching.paths import scope_path_key
from syncope.application.matching.ports import (
    DEFAULT_MATCHING_LIMITS,
    FastHashRuleSpec,
    FilenameRuleSpec,
    FullHashRuleSpec,
    MatchingLimits,
    MatchingOutcome,
    MatchingPolicy,
    MatchingPreparation,
    MatchingScope,
    MatchingSideScope,
    MatchingTrack,
    MatchingUnitOfWorkFactory,
    MatchSide,
    ScoredCandidate,
    TagsRuleSpec,
)
from syncope.config.converters import effective_matching_rules
from syncope.config.models import (
    FastHashRuleConfig,
    FilenameRuleConfig,
    FullHashRuleConfig,
    MatchingConfig,
    TagsRuleConfig,
)
from syncope.config.pairs import DirectoryPairConfig, DirectoryPairsConfig
from syncope.domain.devices.models import (
    DeviceKind,
    RootRole,
    device_path,
    non_track_roots,
    track_roots,
)
from syncope.domain.matching.models import MatchEvidence, MatchReport, TrackMatch
from syncope.domain.tracks.models import Track, TrackDuration, TrackId, TrackTags
from syncope.exceptions import DomainError

_PROGRESS_PUBLISH_CHECKS = 512
_PROGRESS_PUBLISH_CANDIDATES = 128


@dataclass(slots=True)
class _Counters:
    local_loaded: int = 0
    remote_loaded: int = 0
    rule_checks: int = 0
    candidate_pairs: int = 0
    accepted: int = 0
    rejected: int = 0
    unmatched_local: int = 0
    unmatched_remote: int = 0


class MatchingService:
    """Application facade over one scoped read snapshot and the pure rules."""

    def __init__(
        self,
        uow_factory: MatchingUnitOfWorkFactory,
        config: MatchingConfig,
        pairs: DirectoryPairsConfig | None = None,
        *,
        limits: MatchingLimits = DEFAULT_MATCHING_LIMITS,
    ) -> None:
        self._uow_factory = uow_factory
        self._config = config
        self._pairs = pairs
        self._limits = limits

    # ----------------------------------------------------------------- prepare

    def prepare(
        self,
        local: DeviceEntry,
        remote: DeviceEntry,
        pair_id: str | None,
    ) -> MatchingPreparation:
        """Validate the request and freeze scope, policy and journal context."""
        if local.device_id == remote.device_id:
            raise InvalidRequestError("matching requires two different devices")
        if pair_id is not None and (not isinstance(pair_id, str) or not pair_id.strip()):
            raise InvalidRequestError("matching pair id must be a non-empty string or None")
        scope = self._resolve_scope(local, remote, pair_id)
        policy = self._build_policy()
        context = MatchingTaskContext(
            local_device_id=local.device_id,
            remote_device_id=remote.device_id,
            local_kind=local.kind,
            remote_kind=remote.kind,
            scope_fingerprint=scope.fingerprint,
            policy_fingerprint=policy.fingerprint,
            accept_score=policy.accept_score,
            active_rule_count=len(policy.rules),
            algorithm_version=policy.algorithm_version,
            pair_id=scope.pair_id,
            pair_slot=scope.pair_slot,
            scope=scope.scope,
        )
        return MatchingPreparation(scope=scope, policy=policy, context=context)

    def _resolve_scope(self, local: DeviceEntry, remote: DeviceEntry, pair_id: str | None) -> MatchingScope:
        if pair_id is None:
            local_roots, local_denied, local_excluded = self._device_parts(local)
            remote_roots, remote_denied, remote_excluded = self._device_parts(remote)
            scope = MatchingScope(
                local_device_id=local.device_id,
                remote_device_id=remote.device_id,
                local_kind=local.kind,
                remote_kind=remote.kind,
                local_roots=local_roots,
                local_denied=local_denied,
                local_excluded=local_excluded,
                remote_roots=remote_roots,
                remote_denied=remote_denied,
                remote_excluded=remote_excluded,
                scope="device",
            )
            return replace(scope, fingerprint=scope_fingerprint(scope))
        pair = self._find_pair(pair_id)
        local_root = pair.paths.get(local.device_id.value)
        remote_root = pair.paths.get(remote.device_id.value)
        if local_root is None:
            raise InvalidRequestError(f"directory pair {pair_id!r} has no path for device {local.device_id.value!r}")
        if remote_root is None:
            raise InvalidRequestError(f"directory pair {pair_id!r} has no path for device {remote.device_id.value!r}")
        if RootRole.TRACKS not in pair.roles_for(local.device_id.value):
            raise InvalidRequestError(
                f"directory pair {pair_id!r} has no tracks role for device {local.device_id.value!r}"
            )
        if RootRole.TRACKS not in pair.roles_for(remote.device_id.value):
            raise InvalidRequestError(
                f"directory pair {pair_id!r} has no tracks role for device {remote.device_id.value!r}"
            )
        local_roots, local_denied, local_excluded = self._pair_parts(local, local_root)
        remote_roots, remote_denied, remote_excluded = self._pair_parts(remote, remote_root)
        self._validate_paths(local.kind, (*local_roots, *local_denied), local_excluded)
        self._validate_paths(remote.kind, (*remote_roots, *remote_denied), remote_excluded)
        scope = MatchingScope(
            local_device_id=local.device_id,
            remote_device_id=remote.device_id,
            local_kind=local.kind,
            remote_kind=remote.kind,
            pair_id=pair.id,
            pair_slot=pair.slot,
            local_roots=local_roots,
            local_denied=local_denied,
            local_excluded=local_excluded,
            remote_roots=remote_roots,
            remote_denied=remote_denied,
            remote_excluded=remote_excluded,
            scope="pair",
        )
        return replace(scope, fingerprint=scope_fingerprint(scope))

    @staticmethod
    def _device_parts(entry: DeviceEntry) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        """Allowed track roots, nested non-track roots and exclusions of one device."""
        if entry.device is not None:
            return (
                tuple(root.raw for root in track_roots(entry.device)),
                tuple(root.raw for root in non_track_roots(entry.device)),
                tuple(root.raw for root in entry.device.excluded),
            )
        return (
            tuple(root.raw for root in entry.roots if RootRole.TRACKS in root.roles),
            tuple(root.raw for root in entry.roots if RootRole.TRACKS not in root.roles),
            tuple(root.raw for root in entry.excluded),
        )

    def _pair_parts(
        self,
        entry: DeviceEntry,
        outer_root: str,
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        """Nested allow/deny roots inside one explicit pair boundary."""
        if self._pairs is None:
            raise InvalidRequestError("directory pairs are unavailable in this runtime")
        boundary = device_path(entry.kind, outer_root)
        allowed: list[str] = []
        denied: list[str] = []
        for pair in self._pairs.pairs:
            raw = pair.paths.get(entry.device_id.value)
            if raw is None:
                continue
            path = device_path(entry.kind, raw)
            if path != boundary and not path.is_relative_to(boundary):
                continue
            roles = pair.roles_for(entry.device_id.value)
            if RootRole.TRACKS in roles:
                allowed.append(raw)
            else:
                denied.append(raw)
        excluded: list[str] = []
        for pair in self._pairs.pairs:
            excluded.extend(pair.excluded.root.get(entry.device_id.value, ()))
        return tuple(allowed), tuple(denied), tuple(excluded)

    def _find_pair(self, pair_id: str) -> DirectoryPairConfig:
        if self._pairs is None:
            raise InvalidRequestError("directory pairs are unavailable in this runtime")
        pair = next((item for item in self._pairs.pairs if item.id == pair_id), None)
        if pair is None:
            raise InvalidRequestError(f"unknown directory pair id: {pair_id!r}")
        return pair

    @staticmethod
    def _validate_paths(kind: DeviceKind, roots: tuple[str, ...], excluded: tuple[str, ...]) -> None:
        try:
            for raw in (*roots, *excluded):
                scope_path_key(kind, raw)
        except DomainError as exc:
            raise InvalidRequestError("directory pair contains an invalid path scope") from exc

    def _build_policy(self) -> MatchingPolicy:
        specs: list[TagsRuleSpec | FilenameRuleSpec | FastHashRuleSpec | FullHashRuleSpec] = []
        for rule in effective_matching_rules(self._config):
            if isinstance(rule, TagsRuleConfig):
                specs.append(
                    TagsRuleSpec(
                        id=rule.id,
                        priority=rule.priority,
                        weight=rule.weight,
                        duration_tolerance_seconds=rule.duration_tolerance_seconds,
                        fuzzy=rule.fuzzy,
                        min_similarity=rule.min_similarity,
                    )
                )
            elif isinstance(rule, FilenameRuleConfig):
                specs.append(
                    FilenameRuleSpec(
                        id=rule.id,
                        priority=rule.priority,
                        weight=rule.weight,
                        case_sensitive=rule.case_sensitive,
                        strip_extension=rule.strip_extension,
                    )
                )
            elif isinstance(rule, FastHashRuleConfig):
                specs.append(FastHashRuleSpec(id=rule.id, priority=rule.priority, weight=rule.weight))
            elif isinstance(rule, FullHashRuleConfig):
                specs.append(FullHashRuleSpec(id=rule.id, priority=rule.priority, weight=rule.weight))
        if not specs:
            raise InvalidRequestError("matching requires at least one enabled rule with a positive weight")
        policy = MatchingPolicy(rules=tuple(specs), accept_score=self._config.accept_score, limits=self._limits)
        return replace(policy, fingerprint=policy_fingerprint(policy))

    # ----------------------------------------------------------------- execute

    async def execute(
        self,
        preparation: MatchingPreparation,
        *,
        task_id: TaskId,
        on_progress: Callable[[MatchingTaskProgress], None],
        is_stopping: Callable[[], bool],
    ) -> MatchingOutcome:
        """Load one snapshot, run rules and return the transient report."""
        del task_id
        publish = on_progress
        stopping = is_stopping
        counters = _Counters()
        scope = preparation.scope
        policy = preparation.policy
        local_side = MatchingSideScope(
            device_id=scope.local_device_id,
            kind=scope.local_kind,
            side=MatchSide.LOCAL,
            roots=scope.local_roots,
            denied=scope.local_denied,
            excluded=scope.local_excluded,
            limit=policy.limits.max_tracks_per_side,
        )
        remote_side = MatchingSideScope(
            device_id=scope.remote_device_id,
            kind=scope.remote_kind,
            side=MatchSide.REMOTE,
            roots=scope.remote_roots,
            denied=scope.remote_denied,
            excluded=scope.remote_excluded,
            limit=policy.limits.max_tracks_per_side,
        )
        async with self._uow_factory() as uow:
            await uow.begin_read()
            local_tracks = await uow.matching_reads.load_side(local_side)
            self._ensure_loaded(local_tracks, policy.limits, side="local")
            counters.local_loaded = len(local_tracks)
            publish(self._progress(counters))
            remote_tracks = await uow.matching_reads.load_side(remote_side)
            self._ensure_loaded(remote_tracks, policy.limits, side="remote")
            counters.remote_loaded = len(remote_tracks)
            publish(self._progress(counters))
        if stopping():
            raise asyncio.CancelledError
        evidence: dict[tuple[TrackId, TrackId], list[MatchEvidence]] = {}
        seen: set[tuple[TrackId, TrackId, str]] = set()
        last_publish = 0

        def on_checks(count: int) -> None:
            nonlocal last_publish
            counters.rule_checks += count
            if counters.rule_checks > policy.limits.max_rule_checks:
                raise MatchingLimitExceededError(
                    f"matching exceeded the {policy.limits.max_rule_checks} rule check limit"
                )
            if counters.rule_checks - last_publish >= _PROGRESS_PUBLISH_CHECKS:
                last_publish = counters.rule_checks
                publish(self._progress(counters))

        for rule in build_rules(policy.rules):
            async for candidate in rule.match(
                local_tracks,
                remote_tracks,
                is_stopping=stopping,
                on_checks=on_checks,
                limits=policy.limits,
            ):
                if stopping():
                    raise asyncio.CancelledError
                if candidate.local_track_id == candidate.remote_track_id:
                    continue
                key = (candidate.local_track_id, candidate.remote_track_id)
                rule_key = (candidate.local_track_id, candidate.remote_track_id, candidate.rule_id)
                if rule_key in seen:
                    continue
                seen.add(rule_key)
                if key not in evidence:
                    counters.candidate_pairs += 1
                    if counters.candidate_pairs > policy.limits.max_candidate_pairs:
                        raise MatchingLimitExceededError(
                            f"matching exceeded the {policy.limits.max_candidate_pairs} candidate pair limit"
                        )
                    evidence[key] = []
                evidence[key].append(
                    MatchEvidence(kind=candidate.kind.value, score=candidate.score, rule_id=candidate.rule_id)
                )
                if counters.candidate_pairs % _PROGRESS_PUBLISH_CANDIDATES == 0:
                    publish(self._progress(counters))
        return await self._outcome(
            local_tracks,
            remote_tracks,
            evidence,
            counters,
            scope,
            policy,
            publish,
            stopping,
        )

    @staticmethod
    def _ensure_loaded(tracks: tuple[MatchingTrack, ...], limits: MatchingLimits, *, side: str) -> None:
        if len(tracks) > limits.max_tracks_per_side:
            raise MatchingLimitExceededError(f"matching exceeded the {limits.max_tracks_per_side} {side} track limit")

    @staticmethod
    def _progress(counters: _Counters) -> MatchingTaskProgress:
        return MatchingTaskProgress(
            local_loaded=counters.local_loaded,
            remote_loaded=counters.remote_loaded,
            rule_checks=counters.rule_checks,
            candidate_pairs=counters.candidate_pairs,
            accepted=counters.accepted,
            rejected=counters.rejected,
            unmatched_local=counters.unmatched_local,
            unmatched_remote=counters.unmatched_remote,
        )

    async def _outcome(
        self,
        local_tracks: tuple[MatchingTrack, ...],
        remote_tracks: tuple[MatchingTrack, ...],
        evidence: dict[tuple[TrackId, TrackId], list[MatchEvidence]],
        counters: _Counters,
        scope: MatchingScope,
        policy: MatchingPolicy,
        publish: Callable[[MatchingTaskProgress], None],
        stopping: Callable[[], bool],
    ) -> MatchingOutcome:
        priority = {rule.id: rule.priority for rule in policy.rules}
        weight = {rule.id: rule.weight for rule in policy.rules}
        local_by_id = {track.track_id: track for track in local_tracks}
        remote_by_id = {track.track_id: track for track in remote_tracks}
        candidates: list[ScoredCandidate] = []
        accepted_candidates: list[ScoredCandidate] = []
        rejected_candidates: list[ScoredCandidate] = []
        matches: list[TrackMatch] = []
        for index, key in enumerate(sorted(evidence, key=lambda item: (item[0].value, item[1].value)), 1):
            if index % _PROGRESS_PUBLISH_CHECKS == 0:
                if stopping():
                    raise asyncio.CancelledError
                await asyncio.sleep(0)
            local_id, remote_id = key
            local = local_by_id[local_id]
            remote = remote_by_id[remote_id]
            items = tuple(
                sorted(evidence[key], key=lambda item: (priority.get(str(item.rule_id), 0), str(item.rule_id)))
            )
            denominator = fsum(weight[str(item.rule_id)] for item in items)
            weighted = fsum(item.score * weight[str(item.rule_id)] for item in items) / denominator
            accepted = policy.accept_score is None or weighted >= policy.accept_score
            candidate = ScoredCandidate(
                local_track_id=local_id,
                remote_track_id=remote_id,
                weighted_score=weighted,
                accepted=accepted,
                evidence=items,
            )
            candidates.append(candidate)
            if accepted:
                accepted_candidates.append(candidate)
                counters.accepted += 1
            else:
                rejected_candidates.append(candidate)
                counters.rejected += 1
            matches.append(TrackMatch(local=self._to_track(local), remote=self._to_track(remote), evidence=items))
        matched_local = {key[0] for key in evidence}
        matched_remote = {key[1] for key in evidence}
        unmatched: list[Track] = []
        for index, track in enumerate(sorted(local_tracks, key=lambda item: item.track_id.value), 1):
            if index % _PROGRESS_PUBLISH_CHECKS == 0:
                if stopping():
                    raise asyncio.CancelledError
                await asyncio.sleep(0)
            if track.track_id not in matched_local:
                unmatched.append(self._to_track(track))
        unmatched_local = tuple(unmatched)
        unmatched.clear()
        for index, track in enumerate(sorted(remote_tracks, key=lambda item: item.track_id.value), 1):
            if index % _PROGRESS_PUBLISH_CHECKS == 0:
                if stopping():
                    raise asyncio.CancelledError
                await asyncio.sleep(0)
            if track.track_id not in matched_remote:
                unmatched.append(self._to_track(track))
        unmatched_remote = tuple(unmatched)
        counters.unmatched_local = len(unmatched_local)
        counters.unmatched_remote = len(unmatched_remote)
        progress = self._progress(counters)
        publish(progress)
        report = MatchReport(
            matches=tuple(matches),
            unmatched_local=unmatched_local,
            unmatched_remote=unmatched_remote,
        )
        return MatchingOutcome(
            report=report,
            candidates=tuple(candidates),
            accepted=tuple(accepted_candidates),
            rejected=tuple(rejected_candidates),
            progress=progress,
            scope=scope,
            policy=policy,
        )

    @staticmethod
    def _to_track(track: MatchingTrack) -> Track:
        return Track(
            filename=track.filename,
            duration=TrackDuration(track.duration),
            tags=TrackTags(artist=track.artist, title=track.title),
            locations=None,
            track_id=track.track_id,
        )


__all__ = ["MatchingService"]
