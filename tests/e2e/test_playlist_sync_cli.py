"""End-to-end CLI scenarios for playlist discovery, plan, apply and inspect."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from ruamel.yaml import YAML
from sqlalchemy.engine import URL

from factories.playlist_state import PlaylistState
from factories.task_runtime import migrate, subprocess_env
from syncope.db.database import Database
from syncope.domain.devices.models import DeviceId, DeviceKind
from syncope.domain.paths.models import DeviceLocation, location_keys_from_raw
from syncope.domain.tracks.models import (
    FileHash,
    Track,
    TrackDuration,
    TrackId,
    TrackLocationObservation,
)

MTIME = 1_700_000_000
PC_ROOT = r"C:\Music"
PHONE_ROOT = "/storage/emulated/0/Music"
PC_PLAYLIST = PC_ROOT + r"\Mix.m3u8"
PHONE_PLAYLIST = PHONE_ROOT + "/Mix.m3u8"
PC_AUDIO = {"A": PC_ROOT + r"\A.flac", "B": PC_ROOT + r"\B.flac"}
PHONE_AUDIO = {"A": PHONE_ROOT + "/A.flac", "B": PHONE_ROOT + "/B.flac"}
AUDIO_BYTES = {"A": b"audio-a", "B": b"audio-b"}
PC_ID = "a" * 32
PHONE_ID = "b" * 32


def run_cli(config: Path, state: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    env = subprocess_env()
    env["SYNCOPE_FAKE_PLAYLIST_STATE"] = str(state)
    return subprocess.run(
        [sys.executable, "-m", "factories.playlist_process", "--config", str(config), *arguments],
        cwd=config.parent,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=60,
    )


def setup_world(
    tmp_path: Path,
    *,
    manual: bool,
    master: str = "pc",
    phone_entries: tuple[str, ...] = ("A",),
    pc_entries: tuple[str, ...] = ("A", "B"),
    phone_duplicates: str | None = None,
    phone_supported: bool = True,
    phone_missing: bool = False,
    create_missing: bool = False,
) -> tuple[Path, Path]:
    directory = tmp_path / "runtime"
    directory.mkdir()
    (directory / PC_ROOT.replace("\\", "/")).mkdir(parents=True, exist_ok=True)
    config = {
        "schema_version": 1,
        "database": {"url": "sqlite+aiosqlite:///journal.sqlite3"},
        "logging": {"file": None, "console": False},
        "files": {"directory_pairs": "directory_pairs.yaml", "playlist_pairs": "playlist_pairs.yaml"},
        "devices": {
            "master": master if master != "bidirectional" else "bidirectional",
            "items": [
                {"id": "pc", "kind": "windows", "name": "PC", "enabled": True},
                {"id": "phone", "kind": "android", "name": "Phone", "enabled": True, "serial": "fake"},
            ],
        },
        "playlists": {"create_missing": create_missing},
    }
    config_path = directory / "config.yaml"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    pairs = {
        "schema_version": 1,
        "targets": {"pc": PC_ROOT, "phone": PHONE_ROOT},
        "pairs": [{"id": "root", "slot": "music", "paths": {"pc": PC_ROOT, "phone": PHONE_ROOT}}],
    }
    (directory / "directory_pairs.yaml").write_text(json.dumps(pairs), encoding="utf-8")
    pair_config: dict[str, object] = {"schema_version": 1, "pairs": []}
    if manual:
        pair_config["pairs"] = [
            {
                "id": "manual-mix",
                "name": "Mix",
                "source": "manual",
                "matched_by": "manual",
                "master": None if master == "bidirectional" else master,
                "enabled": True,
                "refs": {
                    "pc": {
                        "playlist_id": PC_ID,
                        "path": PC_PLAYLIST,
                        "name": "Mix",
                        "duplicates": None,
                    },
                    "phone": {
                        "playlist_id": PHONE_ID,
                        "path": PHONE_PLAYLIST,
                        "name": "Mix",
                        "duplicates": phone_duplicates,
                    },
                },
            }
        ]
    (directory / "playlist_pairs.yaml").write_text(json.dumps(pair_config), encoding="utf-8")

    state = PlaylistState.create(
        directory / "state.json",
        {"pc": (DeviceKind.WINDOWS, True), "phone": (DeviceKind.ANDROID, phone_supported)},
        {"pc": (PC_ROOT,), "phone": (PHONE_ROOT,)},
    )
    state.write("pc", PC_PLAYLIST, _playlist_bytes(pc_entries), MTIME)
    state.write("phone", PHONE_PLAYLIST, _playlist_bytes(phone_entries), MTIME)
    for name, data in AUDIO_BYTES.items():
        state.write("pc", PC_AUDIO[name], data, MTIME)
        state.write("phone", PHONE_AUDIO[name], data, MTIME)
    if phone_missing:
        state.devices["phone"].files.pop(PHONE_PLAYLIST, None)
        state.save()

    migrate(directory / "journal.sqlite3")
    _seed_catalog(directory / "journal.sqlite3", pc_entries, phone_entries)
    return config_path, directory / "state.json"


def _playlist_bytes(entries: tuple[str, ...]) -> bytes:
    return ("#EXTM3U\n" + "".join(f"{name}.flac\n" for name in entries)).encode("utf-8")


def _absolute_playlist_bytes(device: str, entries: tuple[str, ...]) -> bytes:
    paths = PC_AUDIO if device == "pc" else PHONE_AUDIO
    return ("#EXTM3U\n" + "".join(f"{paths[name]}\n" for name in entries)).encode("utf-8")


def _seed_catalog(database: Path, pc_entries: tuple[str, ...], phone_entries: tuple[str, ...]) -> None:
    async def seed() -> None:
        db = Database(URL.create("sqlite+aiosqlite", database=database.as_posix()))
        try:
            names = sorted(set(pc_entries) | set(phone_entries))
            tracks = []
            for name in names:
                locations = frozenset(
                    {
                        DeviceLocation(DeviceId("pc"), PC_AUDIO[name]),
                        DeviceLocation(DeviceId("phone"), PHONE_AUDIO[name]),
                    }
                )
                digest = hashlib.sha256(AUDIO_BYTES[name]).hexdigest()
                observations = tuple(
                    TrackLocationObservation(
                        location=location,
                        size=len(AUDIO_BYTES[name]),
                        modified_at=datetime.fromtimestamp(MTIME, UTC),
                        last_observed_at=datetime.fromtimestamp(MTIME, UTC),
                        source_task_id="seed",
                        full_hash=FileHash(
                            digest=digest,
                            hashed_bytes=len(AUDIO_BYTES[name]),
                        ),
                    )
                    for location in sorted(locations, key=lambda item: item.raw_path)
                )
                tracks.append(
                    Track(
                        filename=f"{name}.flac",
                        duration=TrackDuration(10),
                        locations=locations,
                        track_id=TrackId(f"track-{name.lower()}"),
                        observations=observations,
                    )
                )
            async with db.unit_of_work() as uow:
                await uow.catalog.apply_batch(tracks, [])
                await uow.commit()
            async with db.engine.begin() as connection:
                from sqlalchemy import text

                for playlist_id, name, device, raw, entries in (
                    (PC_ID, "Mix", "pc", PC_PLAYLIST, pc_entries),
                    (PHONE_ID, "Mix", "phone", PHONE_PLAYLIST, phone_entries),
                ):
                    await connection.execute(
                        text(
                            "INSERT INTO playlists (playlist_id, name, name_fold, filename, relative_path, "
                            "device_id, raw_path, location_key, format) "
                            "VALUES (:playlist_id, :name, 'mix', 'Mix.m3u8', 'Mix.m3u8', :device, :raw, :key, 'm3u8')"
                        ),
                        {
                            "playlist_id": playlist_id,
                            "name": name,
                            "device": device,
                            "raw": raw,
                            "key": location_keys_from_raw(raw).path_key,
                        },
                    )
                    row = (
                        await connection.execute(
                            text("SELECT id FROM playlists WHERE playlist_id = :playlist_id"),
                            {"playlist_id": playlist_id},
                        )
                    ).scalar_one()
                    for position, track_name in enumerate(entries):
                        await connection.execute(
                            text(
                                "INSERT INTO playlist_entries (playlist_id, position, track_id) "
                                "VALUES (:playlist_id, :position, :track_id)"
                            ),
                            {
                                "playlist_id": row,
                                "position": position,
                                "track_id": f"track-{track_name.lower()}",
                            },
                        )
        finally:
            await db.close()

    asyncio.run(seed())


def _payload(process: subprocess.CompletedProcess[str]) -> dict[str, object]:
    assert process.returncode in (0, 2, 3, 4), process.stderr
    return json.loads(process.stdout)


def _load_yaml(path: Path) -> dict[str, object]:
    return YAML(typ="safe").load(path.read_text(encoding="utf-8"))


def test_discovery_dry_and_save_are_durable(tmp_path: Path) -> None:
    config, state = setup_world(tmp_path, manual=False)
    dry = run_cli(
        config,
        state,
        "playlists",
        "discover",
        "--left-device",
        "pc",
        "--right-device",
        "phone",
        "--json",
    )
    assert dry.returncode == 0, dry.stderr
    dry_payload = _payload(dry)
    assert dry_payload["saved_count"] == 0
    assert len(dry_payload["proposals"]) == 1
    assert _load_yaml(config.parent / "playlist_pairs.yaml")["pairs"] == []

    saved = run_cli(
        config,
        state,
        "playlists",
        "discover",
        "--left-device",
        "pc",
        "--right-device",
        "phone",
        "--save",
        "--json",
    )
    assert saved.returncode == 0, saved.stderr
    saved_payload = _payload(saved)
    assert saved_payload["saved_count"] == 1
    pairs = _load_yaml(config.parent / "playlist_pairs.yaml")["pairs"]
    assert len(pairs) == 1
    pair_id = pairs[0]["id"]

    repeated = run_cli(
        config,
        state,
        "playlists",
        "discover",
        "--left-device",
        "pc",
        "--right-device",
        "phone",
        "--save",
        "--json",
    )
    assert repeated.returncode == 0, repeated.stderr
    pairs = _load_yaml(config.parent / "playlist_pairs.yaml")["pairs"]
    assert [pair["id"] for pair in pairs] == [pair_id]


def test_plan_apply_restart_and_repeat(tmp_path: Path) -> None:
    config, state = setup_world(tmp_path, manual=True)
    plan_process = run_cli(
        config,
        state,
        "playlists",
        "sync",
        "plan",
        "--left-device",
        "pc",
        "--right-device",
        "phone",
        "--pair",
        "manual-mix",
        "--json",
    )
    assert plan_process.returncode == 0, plan_process.stderr
    plan_payload = _payload(plan_process)
    plan_id = plan_payload["plan"]["plan_id"]
    assert len(plan_payload["plan"]["writes"]) == 1
    assert "output_utf8" not in plan_payload["plan"]["writes"][0]

    apply_process = run_cli(config, state, "playlists", "sync", "apply", plan_id, "--json")
    assert apply_process.returncode == 0, apply_process.stderr
    applied = _payload(apply_process)
    assert applied["rescan_device_ids"] == ["phone"]
    assert applied["steps"][0]["observation"] == "published"
    world = PlaylistState.load(state)
    assert world.file("phone", PHONE_PLAYLIST).data == _absolute_playlist_bytes("phone", ("A", "B"))
    assert world.file("phone", PHONE_AUDIO["A"]).data == AUDIO_BYTES["A"]

    repeated_apply = run_cli(config, state, "playlists", "sync", "apply", plan_id, "--json")
    assert repeated_apply.returncode == 2, repeated_apply.stderr

    inspected = run_cli(config, state, "playlists", "sync", "inspect", plan_id, "--json")
    assert inspected.returncode == 0, inspected.stderr
    inspected_payload = _payload(inspected)
    assert inspected_payload["steps"][0]["observation"] == "published"
    assert inspected_payload["steps"][0]["backup_available"] is True

    second_plan = run_cli(
        config,
        state,
        "playlists",
        "sync",
        "plan",
        "--left-device",
        "pc",
        "--right-device",
        "phone",
        "--pair",
        "manual-mix",
        "--json",
    )
    assert second_plan.returncode == 0, second_plan.stderr
    assert _payload(second_plan)["plan"]["writes"] == []


def test_stale_target_is_rejected_without_touching_audio(tmp_path: Path) -> None:
    config, state = setup_world(tmp_path, manual=True)
    plan_process = run_cli(
        config,
        state,
        "playlists",
        "sync",
        "plan",
        "--left-device",
        "pc",
        "--right-device",
        "phone",
        "--pair",
        "manual-mix",
        "--json",
    )
    assert plan_process.returncode == 0, plan_process.stderr
    plan_id = _payload(plan_process)["plan"]["plan_id"]
    world = PlaylistState.load(state)
    changed = b"#EXTM3U\nB.flac\n"
    world.write("phone", PHONE_PLAYLIST, changed, MTIME)

    apply_process = run_cli(config, state, "playlists", "sync", "apply", plan_id, "--json")
    assert apply_process.returncode == 4, apply_process.stderr
    applied = _payload(apply_process)
    assert applied["steps"][0]["code"] == "playlist_plan_stale"
    world = PlaylistState.load(state)
    assert world.file("phone", PHONE_PLAYLIST).data == changed
    assert world.file("phone", PHONE_AUDIO["A"]).data == AUDIO_BYTES["A"]


def test_create_missing_playlist_apply_has_no_backup_and_reports_link_state(tmp_path: Path) -> None:
    config, state = setup_world(
        tmp_path,
        manual=True,
        master="pc",
        phone_missing=True,
        create_missing=True,
    )
    plan_process = run_cli(
        config,
        state,
        "playlists",
        "sync",
        "plan",
        "--left-device",
        "pc",
        "--right-device",
        "phone",
        "--pair",
        "manual-mix",
        "--json",
    )
    assert plan_process.returncode == 0, plan_process.stdout + plan_process.stderr
    plan_payload = _payload(plan_process)["plan"]
    write = plan_payload["writes"][0]
    assert write["kind"] == "create"
    assert write["entries_before"] == 0
    assert write["link"] is None
    assert "sha256" not in write["target"]
    plan_id = plan_payload["plan_id"]

    apply_process = run_cli(config, state, "playlists", "sync", "apply", plan_id, "--json")
    assert apply_process.returncode == 0, apply_process.stderr
    assert _payload(apply_process)["steps"][0]["observation"] == "published"
    world = PlaylistState.load(state)
    assert world.file("phone", PHONE_PLAYLIST).data == _absolute_playlist_bytes("phone", ("A", "B"))

    inspected = run_cli(config, state, "playlists", "sync", "inspect", plan_id, "--json")
    assert inspected.returncode == 0, inspected.stderr
    inspected_step = _payload(inspected)["steps"][0]
    assert inspected_step["observation"] == "published"
    assert inspected_step["backup_available"] is False
    assert inspected_step["link_state"] == "not_required"


def test_unpaired_playlist_without_discovery_proposal_creates_a_saved_link(tmp_path: Path) -> None:
    config, state = setup_world(
        tmp_path,
        manual=False,
        master="pc",
        phone_missing=True,
        create_missing=True,
    )
    database = config.parent / "journal.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "DELETE FROM playlist_entries WHERE playlist_id = (SELECT id FROM playlists WHERE playlist_id = ?)",
            (PHONE_ID,),
        )
        connection.execute("DELETE FROM playlists WHERE playlist_id = ?", (PHONE_ID,))
        connection.commit()

    plan_process = run_cli(
        config,
        state,
        "playlists",
        "sync",
        "plan",
        "--left-device",
        "pc",
        "--right-device",
        "phone",
        "--json",
    )
    assert plan_process.returncode == 0, plan_process.stdout + plan_process.stderr
    plan_payload = _payload(plan_process)["plan"]
    write = plan_payload["writes"][0]
    assert write["kind"] == "create"
    assert write["link"]["expected"] is None
    assert write["link"]["desired"]["source"] == "auto"
    assert write["link"]["desired"]["matched_by"] == "created"
    assert write["link"]["desired"]["confidence"] is None

    apply_process = run_cli(config, state, "playlists", "sync", "apply", plan_payload["plan_id"], "--json")
    assert apply_process.returncode == 0, apply_process.stdout + apply_process.stderr
    world = PlaylistState.load(state)
    assert world.file("phone", PHONE_PLAYLIST).data == _absolute_playlist_bytes("phone", ("A", "B"))
    pairs = _load_yaml(config.parent / "playlist_pairs.yaml")["pairs"]
    created = next(pair for pair in pairs if pair["matched_by"] == "created")
    assert created["source"] == "auto"
    assert set(created["refs"]) == {"pc", "phone"}

    inspected = run_cli(config, state, "playlists", "sync", "inspect", plan_payload["plan_id"], "--json")
    assert inspected.returncode == 0, inspected.stdout + inspected.stderr
    assert _payload(inspected)["steps"][0]["link_state"] == "saved"

    second = run_cli(
        config,
        state,
        "playlists",
        "sync",
        "plan",
        "--left-device",
        "pc",
        "--right-device",
        "phone",
        "--json",
    )
    assert second.returncode == 0, second.stdout + second.stderr
    assert _payload(second)["plan"]["writes"] == []


def test_unsupported_phone_reports_partial_and_keeps_playlist(tmp_path: Path) -> None:
    config, state = setup_world(tmp_path, manual=True, phone_supported=False)
    plan_process = run_cli(
        config,
        state,
        "playlists",
        "sync",
        "plan",
        "--left-device",
        "pc",
        "--right-device",
        "phone",
        "--pair",
        "manual-mix",
        "--json",
    )
    assert plan_process.returncode == 0, plan_process.stderr
    plan_id = _payload(plan_process)["plan"]["plan_id"]
    apply_process = run_cli(config, state, "playlists", "sync", "apply", plan_id, "--json")
    assert apply_process.returncode == 3, apply_process.stderr
    applied = _payload(apply_process)
    assert applied["steps"][0]["code"] == "replace_unavailable"
    assert applied["steps"][0]["state"] == "pending"
    assert applied["steps"][0]["backup_available"] is False
    assert applied["blocked_pairs"][0]["pair_id"] == "manual-mix"
    world = PlaylistState.load(state)
    assert world.file("phone", PHONE_PLAYLIST).data == _playlist_bytes(("A",))


def test_ordinary_playlist_commands_still_work_after_sync_routes(tmp_path: Path) -> None:
    config, state = setup_world(tmp_path, manual=True)
    listing = run_cli(config, state, "playlists", "list", "--json")
    assert listing.returncode == 0, listing.stderr
    listed = _payload(listing)
    assert {item["playlist_id"] for item in listed["items"]} == {PC_ID, PHONE_ID}
    showing = run_cli(config, state, "playlists", "show", PC_ID, "--json")
    assert showing.returncode == 0, showing.stderr
    shown = _payload(showing)
    assert [entry["position"] for entry in shown["entries"]] == [0, 1]

    rescanned = run_cli(config, state, "playlists", "scan", "pc", "--json")
    assert rescanned.returncode == 0, rescanned.stderr
    after = _payload(run_cli(config, state, "playlists", "list", "--json"))
    assert PC_ID in {item["playlist_id"] for item in after["items"]}
    reimported = _payload(run_cli(config, state, "playlists", "show", PC_ID, "--json"))
    assert [entry["track_id"] for entry in reimported["entries"]] == ["track-a", "track-b"]
    assert [entry["position"] for entry in reimported["entries"]] == [0, 1]


def test_master_empty_clears_follower_once(tmp_path: Path) -> None:
    config, state = setup_world(tmp_path, manual=True, pc_entries=(), phone_entries=("A",))
    plan_process = run_cli(
        config,
        state,
        "playlists",
        "sync",
        "plan",
        "--left-device",
        "pc",
        "--right-device",
        "phone",
        "--pair",
        "manual-mix",
        "--json",
    )
    assert plan_process.returncode == 0, plan_process.stderr
    plan_payload = _payload(plan_process)["plan"]
    assert len(plan_payload["writes"]) == 1
    assert plan_payload["writes"][0]["entries_before"] == 1
    assert plan_payload["writes"][0]["entries_after"] == 0
    apply_process = run_cli(config, state, "playlists", "sync", "apply", plan_payload["plan_id"], "--json")
    assert apply_process.returncode == 0, apply_process.stderr
    world = PlaylistState.load(state)
    assert world.file("phone", PHONE_PLAYLIST).data == b"#EXTM3U\n"


def test_duplicate_report_and_remove_are_explicit(tmp_path: Path) -> None:
    config, state = setup_world(
        tmp_path,
        manual=True,
        master="bidirectional",
        phone_entries=("A", "A"),
        pc_entries=("A", "B"),
        phone_duplicates="report",
    )
    report_plan = run_cli(
        config,
        state,
        "playlists",
        "sync",
        "plan",
        "--left-device",
        "pc",
        "--right-device",
        "phone",
        "--pair",
        "manual-mix",
        "--json",
    )
    assert report_plan.returncode == 0, report_plan.stderr
    report_payload = _payload(report_plan)["plan"]
    report_pair = report_payload["pairs"][0]
    assert report_pair["duplicates"]
    assert all(duplicate["removed"] is False for duplicate in report_pair["duplicates"])
    assert all(write["duplicates_removed"] == 0 for write in report_payload["writes"])

    pair_config = _load_yaml(config.parent / "playlist_pairs.yaml")
    pair_config["pairs"][0]["refs"]["phone"]["duplicates"] = "remove"
    (config.parent / "playlist_pairs.yaml").write_text(json.dumps(pair_config), encoding="utf-8")
    remove_plan = run_cli(
        config,
        state,
        "playlists",
        "sync",
        "plan",
        "--left-device",
        "pc",
        "--right-device",
        "phone",
        "--pair",
        "manual-mix",
        "--json",
    )
    assert remove_plan.returncode == 0, remove_plan.stderr
    remove_payload = _payload(remove_plan)["plan"]
    remove_pair = remove_payload["pairs"][0]
    assert remove_pair["duplicates"]
    assert all(duplicate["removed"] is True for duplicate in remove_pair["duplicates"])
    phone_writes = [write for write in remove_payload["writes"] if write["target"]["location"]["device_id"] == "phone"]
    assert phone_writes and phone_writes[0]["duplicates_removed"] >= 1
    plan_id = remove_payload["plan_id"]
    apply_process = run_cli(config, state, "playlists", "sync", "apply", plan_id, "--json")
    assert apply_process.returncode == 0, apply_process.stderr
    world = PlaylistState.load(state)
    phone_bytes = world.file("phone", PHONE_PLAYLIST).data
    assert phone_bytes.count(b"A.flac") == 1
