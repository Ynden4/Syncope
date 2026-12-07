"""Application-facing adapter over the persisted playlist pair store."""

from __future__ import annotations

from collections.abc import Sequence

from syncope.application.settings.pairs import PlaylistPair, PlaylistPairs
from syncope.config.converters import from_playlist_pair, to_playlist_pairs
from syncope.config.pairs_store import PlaylistPairStore


class ConfigPlaylistPairStore:
    """Expose `PlaylistPairStore` through application pair values."""

    def __init__(self, store: PlaylistPairStore) -> None:
        self._store = store

    async def load_or_empty(self) -> PlaylistPairs:
        return to_playlist_pairs(await self._store.load_or_empty())

    async def merge_auto(
        self,
        detected: Sequence[PlaylistPair],
        *,
        complete: bool = True,
    ) -> PlaylistPairs:
        merged = await self._store.merge_auto(
            [from_playlist_pair(pair) for pair in detected],
            complete=complete,
        )
        return to_playlist_pairs(merged)

    async def persist_created_ref(
        self,
        expected: PlaylistPair | None,
        desired: PlaylistPair,
    ) -> PlaylistPairs:
        updated = await self._store.persist_created_ref(
            None if expected is None else from_playlist_pair(expected),
            from_playlist_pair(desired),
        )
        return to_playlist_pairs(updated)

    async def pair_digest(self, pair_id: str) -> str | None:
        return await self._store.pair_digest(pair_id)

    async def cleanup_playlist_pair(
        self,
        pair_id: str,
        expected_pair_digest: str,
        *,
        manual: bool,
    ) -> PlaylistPairs:
        updated = await self._store.cleanup_playlist_pair(
            pair_id,
            expected_pair_digest,
            manual=manual,
        )
        return to_playlist_pairs(updated)


__all__ = ["ConfigPlaylistPairStore"]
