"""Local backup exporter: directory validation and exclusive writes."""

from __future__ import annotations

from pathlib import Path

import pytest

from syncope.application.playlists.sync.errors import PlaylistPlanInvalidError
from syncope.infra.fs.backup_export import LocalPlaylistBackupExporter


def test_rejects_relative_missing_and_non_directory_paths(tmp_path: Path) -> None:
    exporter = LocalPlaylistBackupExporter()
    missing = tmp_path / "missing"
    regular_file = tmp_path / "file.txt"
    regular_file.write_text("x", encoding="utf-8")

    for candidate in (Path("relative"), missing, regular_file):
        with pytest.raises(PlaylistPlanInvalidError, match="existing absolute directory"):
            exporter.validate(candidate, ())


def test_rejects_symlinked_backup_directory(tmp_path: Path) -> None:
    exporter = LocalPlaylistBackupExporter()
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is not permitted in this environment")

    with pytest.raises(PlaylistPlanInvalidError, match="existing absolute directory"):
        exporter.validate(link, ())


def test_rejects_a_directory_inside_a_managed_windows_root(tmp_path: Path) -> None:
    exporter = LocalPlaylistBackupExporter()
    root = tmp_path / "managed"
    backup = root / "backups"
    backup.mkdir(parents=True)

    with pytest.raises(PlaylistPlanInvalidError, match="outside every managed Windows root"):
        exporter.validate(backup, (root,))

    outside = tmp_path / "outside"
    outside.mkdir()
    exporter.validate(outside, (root,))


def test_export_writes_exact_bytes_and_never_overwrites(tmp_path: Path) -> None:
    exporter = LocalPlaylistBackupExporter()
    backup = tmp_path / "backups"
    backup.mkdir()
    payload = b"#EXTM3U\nC:\\Music\\A.flac\n"

    exported = exporter.export(backup, (), "plan-1", 2, payload)

    target = Path(exported)
    assert target == backup / "plan-1-2.m3u8"
    assert target.read_bytes() == payload
    with pytest.raises(PlaylistPlanInvalidError, match=r"backup export already exists: plan-1-2\.m3u8"):
        exporter.export(backup, (), "plan-1", 2, b"other")
    assert target.read_bytes() == payload
