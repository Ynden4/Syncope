"""CLI parser and exit-code contracts for playlist discovery and sync."""

from __future__ import annotations

from syncope.application.playlists.sync.discovery import DiscoveryLimitError
from syncope.application.playlists.sync.models import PlaylistSyncPlanNotFoundError
from syncope.main import _exit_code, build_parser
from syncope.ui.cli import render


def test_playlists_discover_arguments() -> None:
    args = build_parser().parse_args(
        [
            "playlists",
            "discover",
            "--left-device",
            "pc",
            "--right-device",
            "phone",
            "--save",
            "--accept-unverified",
            "--json",
        ]
    )
    assert args.command == "playlists"
    assert args.subcommand == "discover"
    assert args.left_device == "pc" and args.right_device == "phone"
    assert args.save is True and args.json is True
    assert args.accept_unverified is True


def test_playlists_sync_nested_arguments() -> None:
    plan = build_parser().parse_args(
        ["playlists", "sync", "plan", "--left-device", "pc", "--right-device", "phone", "--pair", "pair-1"]
    )
    assert plan.subcommand == "sync" and plan.action == "plan"
    assert plan.pair == "pair-1"
    apply = build_parser().parse_args(["playlists", "sync", "apply", "0" * 32])
    assert apply.action == "apply" and apply.plan_id == "0" * 32
    inspect = build_parser().parse_args(["playlists", "sync", "inspect", "0" * 32, "--backup-dir", "C:\\backup"])
    assert inspect.action == "inspect" and inspect.backup_dir == "C:\\backup"


def test_playlist_sync_exit_codes() -> None:
    assert _exit_code(DiscoveryLimitError("limit")) == render.EXIT_PARTIAL
    assert _exit_code(PlaylistSyncPlanNotFoundError("missing")) == render.EXIT_INVALID
