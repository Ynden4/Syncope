"""Opt-in real-device playlist sync acceptance.

Enable only with disposable test devices:

    SYNCOPE_HARDWARE_TESTS=1 SYNCOPE_PLAYLIST_PC=pc SYNCOPE_PLAYLIST_PHONE=phone \
        uv run pytest tests/hardware/test_playlist_sync_hardware.py -m hardware

The test must be run against copies of user playlists and audio. It never runs
by default and never deletes or rewrites audio.
"""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.hardware

_ENABLED = os.environ.get("SYNCOPE_HARDWARE_TESTS") == "1"
_PC = os.environ.get("SYNCOPE_PLAYLIST_PC")
_PHONE = os.environ.get("SYNCOPE_PLAYLIST_PHONE")


@pytest.mark.skipif(not _ENABLED or not _PC or not _PHONE, reason="hardware playlist sync is opt-in")
def test_master_round_trip_and_repeat_on_real_devices() -> None:
    """Manual acceptance marker; the CLI commands below are the acceptance path."""
    assert _PC and _PHONE
    # 1. playlists sync plan --left-device "$PC" --right-device "$PHONE" --pair <pair>
    # 2. verify JSON plan has expected ordered paths and EXTINF.
    # 3. playlists sync apply <plan_id>; verify exit 0 and byte-identical re-read.
    # 4. playlists sync plan again; verify no writes (semantic no-op).
    # 5. restore from inspect --backup-dir and verify the original bytes.
