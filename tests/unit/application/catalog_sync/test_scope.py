"""Scope resolution: all/slot/pair, one-sided slots and target selection."""

from typing import Any

import pytest

from factories.devices import make_android_device, make_root, make_windows_device
from syncope.application.catalog_sync import resolve_sync_scope
from syncope.application.errors import InvalidRequestError
from syncope.config.pairs import DirectoryPairsConfig


def _pairs(*pairs: dict[str, Any], targets: dict[str, str] | None = None) -> DirectoryPairsConfig:
    selected = list(pairs) or [_pair("music", "music", r"C:\Music", "/storage/emulated/0/Music")]
    return DirectoryPairsConfig.model_validate(
        {
            "schema_version": 1,
            "targets": targets or {"pc": "C:\\Music", "phone": "/storage/emulated/0/Music"},
            "pairs": selected,
        }
    )


def _pair(pair_id: str, slot: str, pc: str, phone: str) -> dict[str, Any]:
    return {"id": pair_id, "slot": slot, "paths": {"pc": pc, "phone": phone}}


def test_all_uses_the_sorted_union_and_reports_a_one_sided_slot() -> None:
    pc = make_windows_device(
        roots=(make_root(r"C:\Music", "music"), make_root(r"C:\Books", "books")),
        target_root=make_root(r"C:\Music", "music"),
    )
    phone = make_android_device(
        roots=(make_root("/storage/emulated/0/Music", "music"),),
        target_root=make_root("/storage/emulated/0/Music", "music"),
    )
    scope = resolve_sync_scope(pc, phone, _pairs(), slot=None, pair_id=None)

    assert scope.mode == "all"
    assert [item.slot for item in scope.slots] == ["books", "music"]
    books = scope.slots[0]
    assert books.left_roots == (make_root(r"C:\Books", "books"),)
    assert books.right_roots == ()
    assert books.left_target == make_root(r"C:\Books", "books")
    assert books.right_target is None


def test_explicit_slot_excludes_other_slots() -> None:
    pc = make_windows_device(
        roots=(make_root(r"C:\Music", "music"), make_root(r"C:\Books", "books")),
        target_root=make_root(r"C:\Music", "music"),
    )
    phone = make_android_device(
        roots=(make_root("/storage/emulated/0/Music", "music"), make_root("/storage/emulated/0/Books", "books")),
        target_root=make_root("/storage/emulated/0/Music", "music"),
    )
    scope = resolve_sync_scope(pc, phone, _pairs(), slot="music", pair_id=None)

    assert scope.mode == "slot"
    assert scope.slot == "music"
    assert [item.slot for item in scope.slots] == ["music"]


def test_pair_selects_only_the_two_configured_roots_not_every_mirror() -> None:
    pc_music = make_root(r"C:\Music", "music")
    pc_mirror = make_root(r"C:\MusicBackup", "music")
    phone_music = make_root("/storage/emulated/0/Music", "music")
    phone_mirror = make_root("/storage/emulated/0/Backup", "music")
    pc = make_windows_device(roots=(pc_mirror, pc_music), target_root=pc_mirror)
    phone = make_android_device(roots=(phone_music, phone_mirror), target_root=phone_music)
    pairs = _pairs(_pair("one", "music", r"C:\Music", "/storage/emulated/0/Music"))

    scope = resolve_sync_scope(pc, phone, pairs, slot=None, pair_id="one")

    assert scope.mode == "pair"
    assert scope.pair_id == "one"
    assert scope.slots[0].left_roots == (pc_music,)
    assert scope.slots[0].right_roots == (phone_music,)
    assert scope.slots[0].left_target == pc_music
    assert scope.slots[0].right_target == phone_music


def test_designated_target_wins_over_yaml_order() -> None:
    first = make_root(r"C:\Inbox", "music")
    designated = make_root(r"C:\Music", "music")
    pc = make_windows_device(roots=(first, designated), target_root=designated)
    phone = make_android_device()
    scope = resolve_sync_scope(pc, phone, _pairs(), slot="music", pair_id=None)

    assert scope.slots[0].left_target == designated


def test_ambiguous_mirrors_have_no_target() -> None:
    first = make_root(r"C:\One", "music")
    second = make_root(r"C:\Two", "music")
    pc = make_windows_device(roots=(first, second), target_root=first)
    # target_root is a root of another slot, so slot "music" has two mirrors.
    pc = make_windows_device(
        roots=(first, second, make_root(r"C:\Other", "other")),
        target_root=make_root(r"C:\Other", "other"),
    )
    phone = make_android_device(
        roots=(make_root("/storage/emulated/0/Music", "music"), make_root("/storage/emulated/0/Other", "other")),
        target_root=make_root("/storage/emulated/0/Music", "music"),
    )
    pairs = _pairs(
        _pair("other", "other", r"C:\Other", "/storage/emulated/0/Other"),
        targets={"pc": r"C:\Other", "phone": "/storage/emulated/0/Other"},
    )
    scope = resolve_sync_scope(pc, phone, pairs, slot="music", pair_id=None)

    assert scope.slots[0].left_target is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"slot": "unknown", "pair_id": None},
        {"slot": None, "pair_id": "unknown"},
        {"slot": "music", "pair_id": "one"},
    ],
)
def test_invalid_requests_are_rejected(kwargs: dict[str, Any]) -> None:
    pc = make_windows_device()
    phone = make_android_device()
    with pytest.raises(InvalidRequestError):
        resolve_sync_scope(pc, phone, _pairs(_pair("one", "music", r"C:\Music", "/storage/emulated/0/Music")), **kwargs)


def test_pair_must_contain_both_selected_devices() -> None:
    pc = make_windows_device()
    phone = make_android_device()
    pairs = _pairs(
        {"id": "one", "slot": "music", "paths": {"pc": r"C:\Music"}},
        targets={"pc": r"C:\Music"},
    )
    with pytest.raises(InvalidRequestError):
        resolve_sync_scope(pc, phone, pairs, slot=None, pair_id="one")


def test_same_device_or_same_kind_is_rejected() -> None:
    pc = make_windows_device()
    other_pc = make_windows_device(device_id="pc2")
    with pytest.raises(InvalidRequestError):
        resolve_sync_scope(pc, other_pc, _pairs(), slot=None, pair_id=None)
    with pytest.raises(InvalidRequestError):
        resolve_sync_scope(pc, pc, _pairs(), slot=None, pair_id=None)
