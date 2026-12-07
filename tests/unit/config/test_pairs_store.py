"""Auto-merge semantics of `PlaylistPairStore`."""

import json
from pathlib import Path
from typing import Any

import pytest

from syncope.config.errors import ConfigConflictError, ConfigValidationError
from syncope.config.pairs import PlaylistPairConfig, PlaylistPairSource
from syncope.config.pairs_store import PlaylistPairStore, playlist_pair_digest
from unit.config.helpers import write_text


def detected(
    pair_id: str,
    pc_path: str | None,
    phone_path: str | None,
    *,
    name: str = "Road Trip",
    confidence: float = 0.9,
) -> PlaylistPairConfig:
    refs: dict[str, Any] = {}
    if pc_path is not None:
        refs["pc"] = {"path": pc_path, "name": name}
    if phone_path is not None:
        refs["phone"] = {"path": phone_path, "name": name}
    return PlaylistPairConfig.model_validate(
        {
            "id": pair_id,
            "name": name,
            "source": "auto",
            "confidence": confidence,
            "matched_by": "name",
            "master": None,
            "refs": refs,
        }
    )


def created_pair(
    pair_id: str = "created-1",
    pc_path: str = "C:\\Music\\Playlists\\Created.m3u8",
    phone_path: str = "/storage/emulated/0/Music/Playlists/Created.m3u8",
) -> PlaylistPairConfig:
    return PlaylistPairConfig.model_validate(
        {
            "id": pair_id,
            "name": "Created",
            "source": "auto",
            "confidence": None,
            "matched_by": "created",
            "master": None,
            "enabled": True,
            "refs": {
                "pc": {"path": pc_path, "name": "Created"},
                "phone": {"path": phone_path, "name": "Created"},
            },
        }
    )


def manual_pair(pair_id: str, pc_path: str, phone_path: str) -> dict[str, Any]:
    return {
        "id": pair_id,
        "name": "Manual",
        "source": "manual",
        "confidence": None,
        "matched_by": "manual",
        "master": "pc",
        "enabled": True,
        "refs": {
            "pc": {"playlist_id": None, "path": pc_path, "name": "Manual"},
            "phone": {"playlist_id": None, "path": phone_path, "name": "Manual"},
        },
    }


def write_pairs(path: Path, pairs: list[dict[str, Any]]) -> None:
    write_text(path, json.dumps({"schema_version": 1, "pairs": pairs}))


def make_store(tmp_path: Path) -> PlaylistPairStore:
    return PlaylistPairStore(tmp_path / "config" / "playlist_pairs.yaml", base_dir=tmp_path)


async def test_load_or_empty_does_not_create_the_file(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    config = await store.load_or_empty()

    assert config.pairs == ()
    assert not store.path.exists()


async def test_merge_auto_creates_an_empty_file(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load_or_empty()

    merged = await store.merge_auto([])

    assert store.path.exists()
    assert merged.pairs == ()
    assert "schema_version: 1" in store.path.read_text(encoding="utf-8")


async def test_merge_auto_creates_the_file_with_null_master(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load_or_empty()

    merged = await store.merge_auto(
        [
            detected(
                "auto-1", "C:\\Music\\Playlists\\Road Trip.m3u8", "/storage/emulated/0/Music/Playlists/Road Trip.m3u8"
            )
        ]
    )

    assert store.path.exists()
    assert len(merged.pairs) == 1
    assert merged.pairs[0].master is None
    assert merged.pairs[0].source is PlaylistPairSource.AUTO


async def test_merge_auto_keeps_created_pairs_when_detection_is_complete(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load_or_empty()
    pair = created_pair()
    await store.persist_created_ref(None, pair)

    merged = await store.merge_auto([], complete=True)

    assert [item.id for item in merged.pairs] == ["created-1"]


async def test_persist_created_ref_is_idempotent_and_cas_checked(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load_or_empty()
    pair = created_pair()
    first = await store.persist_created_ref(None, pair)
    second = await store.persist_created_ref(None, pair)
    assert first.pairs == second.pairs == (pair,)

    changed = pair.model_copy(update={"name": "Other"})
    with pytest.raises(ConfigConflictError):
        await store.persist_created_ref(None, changed)


async def test_manual_pairs_are_preserved_and_win_intersections(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    write_pairs(
        store.path,
        [
            manual_pair(
                "manual-1",
                "C:\\Music\\Playlists\\Road Trip.m3u8",
                "/storage/emulated/0/Music/Playlists/Road Trip.m3u8",
            )
        ],
    )
    await store.load()

    merged = await store.merge_auto(
        [
            detected(
                "auto-1",
                "C:\\Music\\Playlists\\Road Trip.m3u8",
                "/storage/emulated/0/Music/Playlists/Road Trip.m3u8",
            ),
            detected("auto-2", "C:\\Music\\Playlists\\Other.m3u8", "/storage/emulated/0/Music/Playlists/Other.m3u8"),
        ]
    )

    assert [pair.id for pair in merged.pairs] == ["manual-1", "auto-2"]
    assert merged.pairs[0].source is PlaylistPairSource.MANUAL
    assert merged.pairs[1].master is None


async def test_auto_pairs_are_updated_and_stale_autos_removed(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    write_pairs(
        store.path,
        [
            {
                "id": "auto-1",
                "name": "Old",
                "source": "auto",
                "confidence": 0.5,
                "matched_by": "name",
                "master": None,
                "enabled": True,
                "refs": {
                    "pc": {"path": "C:\\Music\\Playlists\\One.m3u8", "name": "Old"},
                    "phone": {"path": "/storage/emulated/0/Music/Playlists/One.m3u8", "name": "Old"},
                },
            },
            {
                "id": "auto-stale",
                "name": "Stale",
                "source": "auto",
                "confidence": 0.4,
                "matched_by": "content",
                "master": None,
                "enabled": True,
                "refs": {
                    "pc": {"path": "C:\\Music\\Playlists\\Stale.m3u8", "name": "Stale"},
                    "phone": {"path": "/storage/emulated/0/Music/Playlists/Stale.m3u8", "name": "Stale"},
                },
            },
        ],
    )
    await store.load()

    merged = await store.merge_auto(
        [
            detected(
                "auto-1",
                "C:\\Music\\Playlists\\One.m3u8",
                "/storage/emulated/0/Music/Playlists/One.m3u8",
                name="New",
                confidence=0.99,
            )
        ]
    )

    assert [pair.id for pair in merged.pairs] == ["auto-1"]
    assert merged.pairs[0].name == "New"
    assert merged.pairs[0].confidence == pytest.approx(0.99)


async def test_partial_merge_keeps_stale_auto_pairs(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load_or_empty()
    await store.merge_auto(
        [
            detected("auto-1", "C:\\Music\\Playlists\\One.m3u8", "/storage/emulated/0/Music/Playlists/One.m3u8"),
            detected("auto-2", "C:\\Music\\Playlists\\Two.m3u8", "/storage/emulated/0/Music/Playlists/Two.m3u8"),
        ]
    )

    merged = await store.merge_auto(
        [detected("auto-1", "C:\\Music\\Playlists\\One.m3u8", "/storage/emulated/0/Music/Playlists/One.m3u8")],
        complete=False,
    )

    assert [pair.id for pair in merged.pairs] == ["auto-1", "auto-2"]


async def test_set_master_marks_the_pair_as_manual(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load_or_empty()
    await store.merge_auto(
        [detected("auto-1", "C:\\Music\\Playlists\\One.m3u8", "/storage/emulated/0/Music/Playlists/One.m3u8")]
    )

    updated = await store.set_master("auto-1", "pc")

    pair = updated.pairs[0]
    assert pair.master == "pc"
    assert pair.source is PlaylistPairSource.MANUAL
    assert pair.matched_by.value == "manual"
    assert pair.confidence is None


async def test_set_master_requires_the_device_reference(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load_or_empty()
    await store.merge_auto([detected("auto-1", "C:\\Music\\Playlists\\One.m3u8", None)])

    with pytest.raises(ConfigValidationError):
        await store.set_master("auto-1", "phone")


async def test_unknown_pair_id_is_rejected(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load_or_empty()
    with pytest.raises(ConfigValidationError):
        await store.set_master("missing", None)


async def test_detected_manual_pairs_are_rejected(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load_or_empty()
    manual = PlaylistPairConfig.model_validate(
        manual_pair("m", "C:\\Music\\A.m3u8", "/storage/emulated/0/Music/A.m3u8")
    )
    with pytest.raises(ConfigValidationError):
        await store.merge_auto([manual])


async def test_cleanup_playlist_pair_removes_auto_rows_with_cas(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load_or_empty()
    await store.merge_auto(
        [detected("auto-1", "C:\\Music\\Playlists\\One.m3u8", "/storage/emulated/0/Music/Playlists/One.m3u8")]
    )
    sealed = store.current.pairs[0]

    updated = await store.cleanup_playlist_pair(
        "auto-1",
        playlist_pair_digest(sealed),
        manual=False,
    )
    assert updated.pairs == ()
    assert "pairs: []" in store.path.read_text(encoding="utf-8")


async def test_cleanup_playlist_pair_disables_manual_rows(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    write_pairs(
        store.path,
        [manual_pair("manual-1", "C:\\Music\\Playlists\\Mix.m3u8", "/storage/emulated/0/Music/Playlists/Mix.m3u8")],
    )
    await store.load()
    sealed = store.current.pairs[0]

    updated = await store.cleanup_playlist_pair(
        "manual-1",
        playlist_pair_digest(sealed),
        manual=True,
    )
    assert len(updated.pairs) == 1
    assert updated.pairs[0].enabled is False
    assert updated.pairs[0].source is PlaylistPairSource.MANUAL


async def test_cleanup_playlist_pair_rejects_a_changed_row(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load_or_empty()
    await store.merge_auto(
        [detected("auto-1", "C:\\Music\\Playlists\\One.m3u8", "/storage/emulated/0/Music/Playlists/One.m3u8")]
    )
    before = store.path.read_text(encoding="utf-8")

    with pytest.raises(ConfigConflictError):
        await store.cleanup_playlist_pair("auto-1", "f" * 64, manual=False)
    assert store.path.read_text(encoding="utf-8") == before


async def test_cleanup_playlist_pair_accepts_an_already_removed_row(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load_or_empty()
    updated = await store.cleanup_playlist_pair("missing", "f" * 64, manual=False)
    assert updated.pairs == ()


async def test_pair_digest_reads_the_current_row(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load_or_empty()
    await store.merge_auto(
        [detected("auto-1", "C:\\Music\\Playlists\\One.m3u8", "/storage/emulated/0/Music/Playlists/One.m3u8")]
    )
    pair = store.current.pairs[0]
    assert await store.pair_digest("auto-1") == playlist_pair_digest(pair)
    assert await store.pair_digest("missing") is None


async def test_persist_created_ref_completes_an_incomplete_manual_pair(tmp_path: Path) -> None:
    pc_path = "C:\\Music\\Playlists\\Create.m3u8"
    phone_path = "/storage/emulated/0/Music/Playlists/Create.m3u8"
    row = {
        "id": "manual-1",
        "name": "Manual",
        "source": "manual",
        "confidence": None,
        "matched_by": "manual",
        "master": "bidirectional",
        "enabled": True,
        "refs": {"phone": {"playlist_id": None, "path": phone_path, "name": "Manual"}},
    }
    store = make_store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    write_pairs(store.path, [row])
    await store.load()
    expected = store.current.pairs[0]
    desired = expected.model_copy(
        update={
            "refs": {
                **expected.refs,
                "pc": expected.refs["phone"].model_copy(update={"path": pc_path}),
            }
        }
    )
    updated = await store.persist_created_ref(expected, desired)
    assert len(updated.pairs) == 1
    assert set(updated.pairs[0].refs) == {"pc", "phone"}
    assert updated.pairs[0].source is PlaylistPairSource.MANUAL
    assert pc_path in store.path.read_text(encoding="utf-8")


async def test_persist_created_ref_rejects_changes_beyond_added_refs(tmp_path: Path) -> None:
    row = {
        "id": "manual-1",
        "name": "Manual",
        "source": "manual",
        "confidence": None,
        "matched_by": "manual",
        "master": "pc",
        "enabled": True,
        "refs": {"pc": {"playlist_id": None, "path": "C:\\Music\\Playlists\\Create.m3u8", "name": "Manual"}},
    }
    store = make_store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    write_pairs(store.path, [row])
    await store.load()
    expected = store.current.pairs[0]
    desired = expected.model_copy(
        update={
            "name": "Renamed",
            "refs": {
                **expected.refs,
                "phone": expected.refs["pc"].model_copy(
                    update={"path": "/storage/emulated/0/Music/Playlists/Create.m3u8"}
                ),
            },
        }
    )
    with pytest.raises(ConfigValidationError):
        await store.persist_created_ref(expected, desired)
