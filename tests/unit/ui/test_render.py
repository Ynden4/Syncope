"""Plain CLI renderers keep progress paths labelled and unambiguous."""

from syncope.application.dto.tasks import CatalogTaskProgress, TaskProgress
from syncope.ui.cli.render import format_catalog_progress, format_progress


def test_catalog_progress_labels_the_current_path() -> None:
    line = format_catalog_progress("task-1", CatalogTaskProgress(scanned=1, path=r"C:\Music\song.mp3"))
    assert line == (
        "[task-1] scanned=1 eligible=0 processed=0 created=0 updated=0 skipped=0 "
        r"metadata_errors=0 hash_errors=0 path=C:\Music\song.mp3"
    )


def test_scan_progress_labels_path_or_root() -> None:
    assert format_progress("task-1", TaskProgress(path=r"C:\Music\song.mp3")).endswith(r"path=C:\Music\song.mp3")
    assert format_progress("task-1", TaskProgress(root=r"C:\Music")).endswith(r"root=C:\Music")
    assert format_progress("task-1", TaskProgress()) == "[task-1] directories=0 files=0 issues=0"
