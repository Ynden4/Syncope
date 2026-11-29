"""Compare-and-swap semantics for created playlist pair links (M9)."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from syncope.config.errors import ConfigConflictError
from syncope.config.pairs import PlaylistPairConfig
from syncope.config.pairs_store import PlaylistPairStore
from unit.config.helpers import write_text


def pair_payload(
    pair_id: str,
    refs: dict[str, str],
    *,
    name: str = "Mix",
    source: str = "auto",
    matched_by: str = "created",
    confidence: float | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    return {
        "id": pair_id,
        "name": name,
        "source": source,
        "confidence": confidence,
        "matched_by": matched_by,
        "master": None,
        "enabled": enabled,
        "refs": {device_id: {"path": path, "name": name} for device_id, path in refs.items()},
    }


def pair(pair_id: str, refs: dict[str, str], **kwargs: Any) -> PlaylistPairConfig:
    return PlaylistPairConfig.model_validate(pair_payload(pair_id, refs, **kwargs))


def write_pairs(path: Path, pairs: list[dict[str, Any]]) -> None:
    write_text(path, json.dumps({"schema_version": 1, "pairs": pairs}))


def store(tmp_path: Path) -> PlaylistPairStore:
    return PlaylistPairStore(tmp_path / "config" / "playlist_pairs.yaml", base_dir=tmp_path)


PC = "C:\\Music\\Playlists\\Mix.m3u8"
PHONE = "/storage/emulated/0/Music/Playlists/Mix.m3u8"
PHONE_ALIAS = "/sdcard/Music/Playlists/Mix.m3u8"


async def test_create_repeat_and_append_preserve_other_rows(tmp_path: Path) -> None:
    pair_store = store(tmp_path)
    manual_refs = {
        "pc": "C:\\Music\\Playlists\\Other.m3u8",
        "phone": "/storage/emulated/0/Music/Playlists/Other.m3u8",
    }
    manual = pair("manual-1", manual_refs, source="manual", matched_by="manual")
    write_pairs(pair_store.path, [pair_payload("manual-1", manual_refs, source="manual", matched_by="manual")])

    desired = pair("created-1", {"pc": PC, "phone": PHONE})
    created = await pair_store.persist_created_ref(None, desired)
    assert {item.id for item in created.pairs} == {"manual-1", "created-1"}

    repeated = await pair_store.persist_created_ref(None, desired)
    assert repeated.pairs == created.pairs
    reloaded = await PlaylistPairStore(pair_store.path, base_dir=tmp_path).load()
    assert [item.id for item in reloaded.pairs] == ["manual-1", "created-1"]

    one_sided = pair("created-2", {"pc": "C:\\Music\\Playlists\\Next.m3u8"})
    await pair_store.persist_created_ref(None, one_sided)
    appended = await pair_store.persist_created_ref(
        one_sided,
        pair(
            "created-2",
            {"pc": "C:\\Music\\Playlists\\Next.m3u8", "phone": "/storage/emulated/0/Music/Playlists/Next.m3u8"},
        ),
    )
    by_id = {item.id: item for item in appended.pairs}
    assert set(by_id["created-2"].refs) == {"pc", "phone"}
    assert by_id["manual-1"] == manual
    assert by_id["created-1"] == desired


async def test_alias_collision_with_disabled_row_is_refused(tmp_path: Path) -> None:
    pair_store = store(tmp_path)
    disabled = pair("disabled-1", {"pc": PC, "phone": PHONE_ALIAS}, enabled=False)
    write_pairs(pair_store.path, [pair_payload("disabled-1", {"pc": PC, "phone": PHONE_ALIAS}, enabled=False)])

    with pytest.raises(ConfigConflictError):
        await pair_store.persist_created_ref(None, pair("created-1", {"pc": PC, "phone": PHONE}))
    assert disabled.id == "disabled-1"


async def test_stale_expected_leaves_yaml_bytes_unchanged(tmp_path: Path) -> None:
    pair_store = store(tmp_path)
    expected = pair("created-1", {"pc": PC})
    write_pairs(pair_store.path, [pair_payload("created-1", {"pc": PC})])
    before = pair_store.path.read_bytes()

    with pytest.raises(ConfigConflictError):
        await pair_store.persist_created_ref(
            pair("created-1", {"pc": "C:\\Music\\Playlists\\Other.m3u8"}),
            pair(
                "created-1",
                {"pc": PC, "phone": PHONE},
            ),
        )
    assert pair_store.path.read_bytes() == before
    assert expected.id == "created-1"


async def test_concurrent_create_with_one_path_allows_only_one(tmp_path: Path) -> None:
    pair_store = store(tmp_path)
    first = pair("created-a", {"pc": PC, "phone": PHONE})
    second = pair("created-b", {"pc": "C:\\Music\\Playlists\\Second.m3u8", "phone": PHONE})

    results = await asyncio.gather(
        pair_store.persist_created_ref(None, first),
        pair_store.persist_created_ref(None, second),
        return_exceptions=True,
    )
    succeeded = [result for result in results if not isinstance(result, Exception)]
    failed = [result for result in results if isinstance(result, ConfigConflictError)]
    assert len(succeeded) == 1
    assert len(failed) == 1
    saved = await PlaylistPairStore(pair_store.path, base_dir=tmp_path).load()
    assert len(saved.pairs) == 1
