"""Stores for `directory_pairs.yaml` and `playlist_pairs.yaml` (ADR-0025).

`PlaylistPairStore.merge_auto()` is the boundary used by
`application/playlists`: the application detects pairs and the store preserves
manual records, updates auto records and removes stale auto records.
"""

import asyncio
import re
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError

from syncope.config import defaults
from syncope.config.errors import ConfigConflictError, ConfigNotFoundError, ConfigValidationError
from syncope.config.pairs import (
    PlaylistMatchKind,
    PlaylistPairConfig,
    PlaylistPairsConfig,
    PlaylistPairSource,
    infer_device_kind,
)
from syncope.config.store import YamlConfigStore
from syncope.domain.devices.models import path_key

_ANDROID_EMULATED = re.compile(r"^/storage/emulated/(\d+)(?=/|$)")
_ANDROID_PRIMARY_ALIASES = (
    "/sdcard",
    "/storage/self/primary",
    "/mnt/sdcard",
    "/storage/emulated/legacy",
)


def _android_path_forms(raw: str) -> set[str]:
    """Equivalent primary-storage spellings for one Android path."""
    match = _ANDROID_EMULATED.match(raw)
    if match is not None:
        user = match.group(1)
        rest = raw[len(match.group(0)) :]
        if user != "0":
            return {f"/storage/emulated/{user}{rest}"}
        return {f"/storage/emulated/0{rest}", *(f"{alias}{rest}" for alias in _ANDROID_PRIMARY_ALIASES)}
    for alias in _ANDROID_PRIMARY_ALIASES:
        if raw == alias or raw.startswith(alias + "/"):
            rest = raw[len(alias) :]
            return {f"/storage/emulated/0{rest}", *(f"{item}{rest}" for item in _ANDROID_PRIMARY_ALIASES)}
    return {raw}


def _side_keys(pair: PlaylistPairConfig) -> set[tuple[str, str]]:
    keys: set[tuple[str, str]] = set()
    for device_id, ref in pair.refs.items():
        kind = infer_device_kind(ref.path)
        if kind.value == "android":
            keys.update((device_id, path_key(kind, form)) for form in _android_path_forms(ref.path))
        else:
            keys.add((device_id, path_key(kind, ref.path)))
    return keys


def _plain_pair(pair: PlaylistPairConfig) -> PlaylistPairConfig:
    """Rebuild a pair with ordinary dict refs (sealed links use read-only maps)."""
    payload = pair.model_dump(mode="json", exclude={"refs"})
    payload["refs"] = {device_id: ref.model_dump(mode="json") for device_id, ref in pair.refs.items()}
    return PlaylistPairConfig.model_validate(payload)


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
        async with self._lock:
            current = await self._load_actual_locked()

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
                    if not complete or previous.matched_by is PlaylistMatchKind.CREATED:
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
            updated = await self._replace_pairs_locked(merged)
            subscribers = list(self._subscribers)
        await self._notify(subscribers, updated)
        return updated

    async def persist_created_ref(
        self,
        expected: PlaylistPairConfig | None,
        desired: PlaylistPairConfig,
    ) -> PlaylistPairsConfig:
        """Add or update one exact created ref with compare-and-swap semantics.

        The current file is re-read under the store lock. An already persisted
        exact `desired` record is success; otherwise `expected` must match the
        current row (or be absent) and no other pair may own one of its paths.
        """
        expected = None if expected is None else _plain_pair(expected)
        desired = _plain_pair(desired)
        if desired.source is not PlaylistPairSource.AUTO:
            raise ConfigValidationError("created playlist refs must be auto pairs")
        if expected is None and desired.matched_by is not PlaylistMatchKind.CREATED:
            raise ConfigValidationError("a new created playlist pair must use matched_by=created")
        async with self._lock:
            current = await self._load_actual_locked()
            existing = next((pair for pair in current.pairs if pair.id == desired.id), None)
            if existing == desired:
                return current
            if expected is None:
                if existing is not None:
                    raise ConfigConflictError(f"playlist pair {desired.id!r} already exists")
                candidate = (*current.pairs, desired)
            else:
                if existing != expected:
                    raise ConfigConflictError(f"playlist pair {desired.id!r} no longer matches the expected state")
                candidate = tuple(desired if pair.id == expected.id else pair for pair in current.pairs)
            desired_keys = _side_keys(desired)
            for pair in candidate:
                if pair.id == desired.id:
                    continue
                if desired_keys & _side_keys(pair):
                    raise ConfigConflictError(f"playlist path for {desired.id!r} is already reserved")
            try:
                updated_config = PlaylistPairsConfig(
                    schema_version=current.schema_version,
                    pairs=candidate,
                )
            except ValidationError as exc:
                raise ConfigValidationError(
                    "created playlist pair is invalid",
                    [f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors()],
                ) from exc
            updated = await self._replace_pairs_locked(updated_config)
            subscribers = list(self._subscribers)
        await self._notify(subscribers, updated)
        return updated

    async def _load_actual_locked(self) -> PlaylistPairsConfig:
        """Read the current file while holding `_lock` and refresh the cache."""
        try:
            value, digest = await asyncio.to_thread(self._read)
        except ConfigNotFoundError:
            value = PlaylistPairsConfig(schema_version=defaults.SCHEMA_VERSION, pairs=())
            digest = None
        self._current = value
        self._hash = digest
        return value

    async def _replace_pairs_locked(self, config: PlaylistPairsConfig) -> PlaylistPairsConfig:
        """Rewrite the pairs branch from a value that was just read."""
        return await self._update_section_locked(
            ("pairs",),
            [pair.model_dump(mode="json") for pair in config.pairs],
        )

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
