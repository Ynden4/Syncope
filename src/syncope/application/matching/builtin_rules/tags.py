"""Tag-based matching over a duration-indexed remote set."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable

from syncope.application.matching.builtin_rules.common import yield_to_loop
from syncope.application.matching.builtin_rules.normalize import levenshtein_similarity
from syncope.application.matching.ports import (
    MatchingLimits,
    MatchingTrack,
    RuleCandidate,
    TagsRuleSpec,
)


class TagsRule:
    """Strict or bounded-fuzzy artist/title comparison with a duration window."""

    def __init__(self, spec: TagsRuleSpec) -> None:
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
        by_duration: dict[int, list[MatchingTrack]] = {}
        for track in sorted(remote_tracks, key=lambda item: item.track_id.value):
            if track.artist is None or track.title is None:
                continue
            by_duration.setdefault(track.duration, []).append(track)
        checks = 0
        for local in sorted(local_tracks, key=lambda item: item.track_id.value):
            if local.artist is None or local.title is None:
                continue
            low = local.duration - self.spec.duration_tolerance_seconds
            high = local.duration + self.spec.duration_tolerance_seconds
            for duration in range(low, high + 1):
                for remote in by_duration.get(duration, ()):
                    checks += 1
                    on_checks(1)
                    score = self._score(local, remote)
                    if score is not None:
                        yield RuleCandidate(
                            rule_id=self.spec.id,
                            kind=self.spec.kind,
                            local_track_id=local.track_id,
                            remote_track_id=remote.track_id,
                            score=score,
                        )
                    if not await yield_to_loop(checks, is_stopping):
                        return

    def _score(self, local: MatchingTrack, remote: MatchingTrack) -> float | None:
        assert local.artist is not None and local.title is not None
        assert remote.artist is not None and remote.title is not None
        if local.artist == remote.artist and local.title == remote.title:
            return 1.0
        if not self.spec.fuzzy:
            return None
        artist = levenshtein_similarity(local.artist, remote.artist, min_similarity=self.spec.min_similarity)
        if artist is None:
            return None
        title = levenshtein_similarity(local.title, remote.title, min_similarity=self.spec.min_similarity)
        if title is None:
            return None
        score = min(artist, title)
        return score if score >= self.spec.min_similarity else None


__all__ = ["TagsRule"]
