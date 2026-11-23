"""Fast (prefix) hash matching with strict policy compatibility."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable

from syncope.application.matching.builtin_rules.common import yield_to_loop
from syncope.application.matching.builtin_rules.hash_utils import fast_hash_key
from syncope.application.matching.ports import (
    FastHashRuleSpec,
    MatchingLimits,
    MatchingTrack,
    RuleCandidate,
)
from syncope.domain.tracks.models import TrackLocationObservation


class FastHashRule:
    """Match equal fast digests under the same algorithm/version/prefix/coverage."""

    def __init__(self, spec: FastHashRuleSpec) -> None:
        self.spec = spec

    async def match(
        self,
        local_tracks: tuple[MatchingTrack, ...],
        remote_tracks: tuple[MatchingTrack, ...],
        *,
        is_stopping: Callable[[], bool],
        on_checks: Callable[[int], None],
        limits: MatchingLimits,
    ) -> AsyncIterator[RuleCandidate]:
        del limits
        index: dict[
            tuple[str, int, int | None, int, str], dict[str, tuple[MatchingTrack, TrackLocationObservation]]
        ] = {}
        for track in sorted(remote_tracks, key=lambda item: item.track_id.value):
            for observation in track.observations:
                key = fast_hash_key(observation)
                if key is None:
                    continue
                index.setdefault(key, {}).setdefault(track.track_id.value, (track, observation))
        checks = 0
        for local in sorted(local_tracks, key=lambda item: item.track_id.value):
            best: dict[str, tuple[float, MatchingTrack]] = {}
            for observation in local.observations:
                key = fast_hash_key(observation)
                if key is None:
                    continue
                for remote_id, (remote, remote_observation) in sorted(index.get(key, {}).items()):
                    checks += 1
                    on_checks(1)
                    score = 1.0 if observation.size == remote_observation.size else 0.5
                    current = best.get(remote_id)
                    if current is None or score > current[0]:
                        best[remote_id] = (score, remote)
                    if not await yield_to_loop(checks, is_stopping):
                        return
            for emitted, remote_id in enumerate(sorted(best), 1):
                score, remote = best[remote_id]
                yield RuleCandidate(
                    rule_id=self.spec.id,
                    kind=self.spec.kind,
                    local_track_id=local.track_id,
                    remote_track_id=remote.track_id,
                    score=score,
                )
                if not await yield_to_loop(emitted, is_stopping):
                    return


__all__ = ["FastHashRule"]
