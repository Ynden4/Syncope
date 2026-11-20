"""Plain CLI renderers keep progress paths labelled and unambiguous."""

from factories.tracks import make_track
from syncope.application.dto.serialization import track_to_dict
from syncope.application.dto.tasks import CatalogTaskProgress, TaskProgress
from syncope.domain.tracks.models import TrackTags
from syncope.ui.cli.render import format_catalog_progress, format_progress, format_track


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


def raw_track():
    return make_track(
        tags=TrackTags(
            artist="Artist",
            title="Title",
            raw_tags=(("genre", ("Rock", "Pop")), ("comment", ("Hello",))),
        )
    )


def test_show_prints_raw_tags_compactly() -> None:
    rendered = format_track(raw_track())
    assert "raw_tags: genre=Rock | Pop; comment=Hello" in rendered


def test_track_json_includes_raw_tags() -> None:
    payload = track_to_dict(raw_track())
    assert payload["raw_tags"] == {"genre": ["Rock", "Pop"], "comment": ["Hello"]}
