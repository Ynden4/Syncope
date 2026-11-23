"""Exact filename matching over a normalized index."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable

from syncope.application.matching.builtin_rules.common import yield_to_loop
from syncope.application.matching.builtin_rules.normalize import normalize_filename
from syncope.application.matching.ports import (
    FilenameRuleSpec,
    MatchingLimits,
    MatchingTrack,
    RuleCandidate,
)


class FilenameRule:
    """Compare `Track.filename`, not an arbitrary location basename."""

    def __init__(self, spec: FilenameRuleSpec) -> None:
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
        by_key: dict[str, list[MatchingTrack]] = {}
        for track in sorted(remote_tracks, key=lambda item: item.track_id.value):
            key = normalize_filename(
                track.filename,
                case_sensitive=self.spec.case_sensitive,
                strip_extension=self.spec.strip_extension,
            )
            if key is not None:
                by_key.setdefault(key, []).append(track)
        checks = 0
        for local in sorted(local_tracks, key=lambda item: item.track_id.value):
            key = normalize_filename(
                local.filename,
                case_sensitive=self.spec.case_sensitive,
                strip_extension=self.spec.strip_extension,
            )
            if key is None:
                continue
            for remote in by_key.get(key, ()):
                checks += 1
                on_checks(1)
                yield RuleCandidate(
                    rule_id=self.spec.id,
                    kind=self.spec.kind,
                    local_track_id=local.track_id,
                    remote_track_id=remote.track_id,
                    score=1.0,
                )
                if not await yield_to_loop(checks, is_stopping):
                    return


__all__ = ["FilenameRule"]
