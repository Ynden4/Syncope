"""Stores for `directory_pairs.yaml` and `playlist_pairs.yaml` (ADR-0025).

`PlaylistPairStore.merge_auto()` is the boundary used by
`application/playlists`: the application detects pairs and the store preserves
manual records, updates auto records and removes stale auto records.
"""

from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError

from syncope.config import defaults
from syncope.config.errors import ConfigNotFoundError, ConfigValidationError
from syncope.config.pairs import (
    PlaylistMatchKind,
    PlaylistPairConfig,
    PlaylistPairsConfig,
    PlaylistPairSource,
    infer_device_kind,
)
from syncope.config.store import YamlConfigStore
from syncope.domain.devices.models import path_key


def _side_keys(pair: PlaylistPairConfig) -> set[tuple[str, str]]:
    keys: set[tuple[str, str]] = set()
    for device_id, ref in pair.refs.items():
        kind = infer_device_kind(ref.path)
        keys.add((device_id, path_key(kind, ref.path)))
    return keys


class PlaylistPairStore(YamlConfigStore[PlaylistPairsConfig]):
    """Store for the auto-populated `config/playlist_pairs.yaml` file."""

    _allow_missing_file = True

    def __init__(self, path: str | Path, *, base_dir: Path | None = None) -> None:
        super().__init__(
            path,
            PlaylistPairsConfig,
            base_dir=base_dir,
            example_hint=defaults.PLAYLIST_PAIRS_EXAMPLE_PATH,
        )

    async def load_or_empty(self) -> PlaylistPairsConfig:
        """Load the file or publish an empty configuration when it does not exist yet."""
        try:
            return await self.load()
        except ConfigNotFoundError:
            async with self._lock:
                value = PlaylistPairsConfig(schema_version=defaults.SCHEMA_VERSION, pairs=())
                self._current = value
                self._hash = None
                self._version += 1
                subscribers = list(self._subscribers)
            await self._notify(subscribers, value)
            return value

    async def merge_auto(
        self,
        detected: Sequence[PlaylistPairConfig],
        *,
        complete: bool = True,
    ) -> PlaylistPairsConfig:
        """Merge the detected auto pairs into the file, preserving manual records.

        `complete=False` is for partial scans: existing auto pairs that are not
        present in `detected` are kept instead of being removed.
        """
        if self._current is None:
            current = await self.load_or_empty()
        else:
            current = self._current

        manual = [pair for pair in current.pairs if pair.source is PlaylistPairSource.MANUAL]
        manual_keys: set[tuple[str, str]] = set()
        for pair in manual:
            manual_keys.update(_side_keys(pair))

        detected_pairs: list[PlaylistPairConfig] = []
        for pair in detected:
            if pair.source is not PlaylistPairSource.AUTO:
                raise ConfigValidationError("detected playlist pairs must have source=auto")
            if _side_keys(pair) & manual_keys:
                continue
            detected_pairs.append(pair)
        detected_by_id = {pair.id: pair for pair in detected_pairs}
        if len(detected_by_id) != len(detected_pairs):
            raise ConfigValidationError("detected playlist pairs must have unique ids")

        merged_auto: list[PlaylistPairConfig] = []
        used: set[str] = set()
        for previous in current.pairs:
            if previous.source is not PlaylistPairSource.AUTO:
                continue
            replacement = detected_by_id.get(previous.id)
            if replacement is None:
                if not complete:
                    merged_auto.append(previous)
                continue
            merged_auto.append(replacement.model_copy(update={"master": previous.master}))
            used.add(previous.id)
        for pair in detected_pairs:
            if pair.id in used:
                continue
            merged_auto.append(pair.model_copy(update={"master": None}))

        try:
            merged = PlaylistPairsConfig(
                schema_version=current.schema_version,
                pairs=(*manual, *merged_auto),
            )
        except ValidationError as exc:
            raise ConfigValidationError(
                "merged playlist pairs are invalid",
                [f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors()],
            ) from exc
        if merged.pairs == current.pairs and self._hash is not None:
            return current
        return await self.update_section(("pairs",), [pair.model_dump(mode="json") for pair in merged.pairs])

    async def set_master(self, pair_id: str, master: str | None) -> PlaylistPairsConfig:
        """Set the master device id and mark the pair as manually edited."""
        if self._current is None:
            await self.load_or_empty()
        current = self.current
        pairs = list(current.pairs)
        for index, pair in enumerate(pairs):
            if pair.id != pair_id:
                continue
            if master is not None and master not in pair.refs:
                raise ConfigValidationError(f"playlist pair {pair_id!r} has no reference for device {master!r}")
            pairs[index] = pair.model_copy(
                update={
                    "master": master,
                    "source": PlaylistPairSource.MANUAL,
                    "matched_by": PlaylistMatchKind.MANUAL,
                    "confidence": None,
                }
            )
            return await self.update_section(("pairs",), [item.model_dump(mode="json") for item in pairs])
        raise ConfigValidationError(f"unknown playlist pair id: {pair_id!r}")


__all__ = ["PlaylistPairStore"]
