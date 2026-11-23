"""Complete full-hash matching; partial or incompatible observations never match."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable

from syncope.application.matching.builtin_rules.common import yield_to_loop
from syncope.application.matching.builtin_rules.hash_utils import full_hash_key
from syncope.application.matching.ports import (
    FullHashRuleSpec,
    MatchingLimits,
    MatchingTrack,
    RuleCandidate,
)


class FullHashRule:
    """Match complete full digests with identical policy and observed size."""

    def __init__(self, spec: FullHashRuleSpec) -> None:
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
        index: dict[tuple[str, int, int, str], dict[str, MatchingTrack]] = {}
        for track in sorted(remote_tracks, key=lambda item: item.track_id.value):
            for observation in track.observations:
                key = full_hash_key(observation)
                if key is None:
                    continue
                index.setdefault(key, {}).setdefault(track.track_id.value, track)
        checks = 0
        for local in sorted(local_tracks, key=lambda item: item.track_id.value):
            best: dict[str, MatchingTrack] = {}
            for observation in local.observations:
                key = full_hash_key(observation)
                if key is None:
                    continue
                for remote_id, remote in sorted(index.get(key, {}).items()):
                    checks += 1
                    on_checks(1)
                    best.setdefault(remote_id, remote)
                    if not await yield_to_loop(checks, is_stopping):
                        return
            for emitted, remote_id in enumerate(sorted(best), 1):
                yield RuleCandidate(
                    rule_id=self.spec.id,
                    kind=self.spec.kind,
                    local_track_id=local.track_id,
                    remote_track_id=best[remote_id].track_id,
                    score=1.0,
                )
                if not await yield_to_loop(emitted, is_stopping):
                    return


__all__ = ["FullHashRule"]
