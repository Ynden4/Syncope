"""Mutagen adapter: recognized formats, tags, duration and bounded failures."""

from __future__ import annotations

from pathlib import Path

from factories.audio import write_flac, write_mp3, write_wav
from syncope.domain.catalog.models import CatalogDiagnosticKind, MetadataStatus, TagMode
from syncope.domain.tracks.models import TrackFormat
from syncope.infra.metadata.mutagen_reader import detect_format, parse_metadata


def parse(path: Path):
    with path.open("rb") as handle:
        return parse_metadata(handle, filename=path.name, path=str(path))


def parse_mode(path: Path, tag_mode: TagMode):
    with path.open("rb") as handle:
        return parse_metadata(handle, filename=path.name, path=str(path), tag_mode=tag_mode)


def test_wav_duration_and_empty_tags(tmp_path: Path) -> None:
    result = parse(write_wav(tmp_path / "tone.wav", frames=8000, framerate=8000))
    assert result.status is MetadataStatus.PARSED and result.ok
    assert result.metadata is not None
    assert result.metadata.duration.value == 1
    assert result.metadata.tags.format is TrackFormat.WAV
    assert result.metadata.tags.artist is None


def test_flac_multi_value_tags_and_numeric_fields(tmp_path: Path) -> None:
    path = write_flac(
        tmp_path / "song.flac",
        comments=(
            "artist=First",
            "artist=Second",
            "title= Song ",
            "album=Album",
            "albumartist=Various",
            "date=2021-05-01",
            "tracknumber=3/12",
            "discnumber=1/2",
        ),
    )
    result = parse(path)
    assert result.ok and result.metadata is not None
    tags = result.metadata.tags
    assert result.metadata.duration.value == 2
    assert tags.format is TrackFormat.FLAC
    assert tags.artist == "First; Second"
    assert tags.title == "Song"
    assert tags.album == "Album"
    assert tags.album_artist == "Various"
    assert tags.year == 2021
    assert tags.track_number == 3
    assert tags.disc_number == 1


def test_flac_without_tags_is_still_valid(tmp_path: Path) -> None:
    result = parse(write_flac(tmp_path / "plain.flac"))
    assert result.ok and result.metadata is not None
    assert result.metadata.tags.artist is None


def test_mp3_duration_rounds_and_bitrate_is_reported(tmp_path: Path) -> None:
    result = parse(write_mp3(tmp_path / "song.mp3"))
    assert result.ok and result.metadata is not None
    assert result.metadata.tags.format is TrackFormat.MP3
    assert result.metadata.duration.value == 1
    assert result.metadata.tags.bitrate == 128000


def test_malformed_audio_is_a_bounded_diagnostic(tmp_path: Path) -> None:
    path = tmp_path / "broken.mp3"
    path.write_bytes(b"this is not an audio stream")
    result = parse(path)
    assert result.status in (MetadataStatus.UNSUPPORTED, MetadataStatus.READ_ERROR)
    assert result.metadata is None
    assert result.diagnostics and result.diagnostics[0].kind in (
        CatalogDiagnosticKind.UNSUPPORTED_FORMAT,
        CatalogDiagnosticKind.METADATA_ERROR,
    )


def test_zero_length_audio_is_invalid_duration(tmp_path: Path) -> None:
    result = parse(write_wav(tmp_path / "empty.wav", frames=0))
    assert result.status is MetadataStatus.INVALID_DURATION
    assert result.metadata is None


def test_invalid_numeric_tag_keeps_metadata_with_diagnostic(tmp_path: Path) -> None:
    result = parse(write_flac(tmp_path / "bad-number.flac", comments=("tracknumber=not-a-number",)))
    assert result.ok and result.metadata is not None
    assert result.metadata.tags.track_number is None
    assert result.metadata.tags.raw_tags == ()
    assert any(item.kind is CatalogDiagnosticKind.INVALID_TAG for item in result.diagnostics)


def test_strict_missing_artist_and_title_is_missing_tags(tmp_path: Path) -> None:
    result = parse_mode(write_flac(tmp_path / "plain.flac"), TagMode.STRICT)
    assert result.status is MetadataStatus.MISSING_TAGS
    assert result.metadata is None
    assert any(item.kind is CatalogDiagnosticKind.MISSING_TAGS for item in result.diagnostics)


def test_strict_allows_one_present_tag_and_keeps_invalid_numeric_diagnostic(tmp_path: Path) -> None:
    path = write_flac(tmp_path / "artist-only.flac", comments=("artist=Artist", "tracknumber=bad"))
    result = parse_mode(path, TagMode.STRICT)
    assert result.ok and result.metadata is not None
    assert result.metadata.tags.artist == "Artist"
    assert result.metadata.tags.title is None
    assert result.metadata.tags.track_number is None
    assert any(item.kind is CatalogDiagnosticKind.INVALID_TAG for item in result.diagnostics)
    assert not any(item.kind is CatalogDiagnosticKind.MISSING_TAGS for item in result.diagnostics)


def test_normal_mode_does_not_collect_raw_tags(tmp_path: Path) -> None:
    result = parse(write_flac(tmp_path / "tagged.flac", comments=("artist=Artist", "genre=Rock")))
    assert result.ok and result.metadata is not None
    assert result.metadata.tags.raw_tags == ()
    assert not any(item.kind is CatalogDiagnosticKind.RAW_TAGS_TRUNCATED for item in result.diagnostics)


def test_lenient_invalid_numeric_tags_are_preserved_without_invalid_tag(tmp_path: Path) -> None:
    path = write_flac(
        tmp_path / "lenient.flac",
        comments=("artist=Artist", "tracknumber=bad", "discnumber=worse"),
    )
    result = parse_mode(path, TagMode.LENIENT)
    assert result.ok and result.metadata is not None
    tags = result.metadata.tags
    assert tags.track_number is None and tags.disc_number is None
    raw = dict(tags.raw_tags)
    assert raw["tracknumber"] == ("bad",)
    assert raw["discnumber"] == ("worse",)
    assert not any(item.kind is CatalogDiagnosticKind.INVALID_TAG for item in result.diagnostics)


def test_lenient_preserves_all_textual_raw_tags(tmp_path: Path) -> None:
    path = write_flac(
        tmp_path / "all-tags.flac",
        comments=("artist=First", "artist=Second", "genre=Rock", "comment=Hello", "custom=Value"),
    )
    result = parse_mode(path, TagMode.LENIENT)
    assert result.ok and result.metadata is not None
    raw = dict(result.metadata.tags.raw_tags)
    assert raw["artist"] == ("First", "Second")
    assert raw["genre"] == ("Rock",)
    assert raw["comment"] == ("Hello",)
    assert raw["custom"] == ("Value",)


def test_lenient_skips_binary_and_oversized_raw_tags(tmp_path: Path) -> None:
    from mutagen.id3 import APIC, TIT2, TPE1
    from mutagen.mp3 import MP3

    path = write_mp3(tmp_path / "binary.mp3")
    audio = MP3(path)
    audio.add_tags()
    assert audio.tags is not None
    audio.tags.add(TPE1(encoding=3, text=["Artist"]))
    audio.tags.add(TIT2(encoding=3, text=["x" * 600]))
    audio.tags.add(APIC(encoding=3, mime="image/png", type=3, desc="cover", data=b"binary-payload"))
    audio.save()

    result = parse_mode(path, TagMode.LENIENT)
    assert result.ok and result.metadata is not None
    raw = dict(result.metadata.tags.raw_tags)
    assert raw["TPE1"] == ("Artist",)
    assert "TIT2" not in raw
    assert not any(key.startswith("APIC") for key in raw)
    assert any(item.kind is CatalogDiagnosticKind.RAW_TAGS_TRUNCATED for item in result.diagnostics)


def test_lenient_truncates_repeated_raw_values(tmp_path: Path) -> None:
    comments = tuple(f"artist=Value{index}" for index in range(20))
    path = write_flac(tmp_path / "many-values.flac", comments=comments)
    result = parse_mode(path, TagMode.LENIENT)
    assert result.ok and result.metadata is not None
    raw = dict(result.metadata.tags.raw_tags)
    assert raw["artist"] == tuple(f"Value{index}" for index in range(16))
    assert any(item.kind is CatalogDiagnosticKind.RAW_TAGS_TRUNCATED for item in result.diagnostics)


def test_id3_frames_are_unwrapped_for_tags_and_numbers(tmp_path: Path) -> None:
    from mutagen.id3 import TALB, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK
    from mutagen.mp3 import MP3

    path = write_mp3(tmp_path / "tagged.mp3")
    audio = MP3(path)
    audio.add_tags()
    assert audio.tags is not None
    audio.tags.add(TPE1(encoding=3, text=["Artist"]))
    audio.tags.add(TIT2(encoding=3, text=["Title"]))
    audio.tags.add(TALB(encoding=3, text=["Album"]))
    audio.tags.add(TPE2(encoding=3, text=["Album Artist"]))
    audio.tags.add(TDRC(encoding=3, text=["2021-05-01"]))
    audio.tags.add(TRCK(encoding=3, text=["15/15"]))
    audio.tags.add(TPOS(encoding=3, text=["1/2"]))
    audio.save()

    result = parse(path)
    assert result.ok and result.metadata is not None
    tags = result.metadata.tags
    assert tags.artist == "Artist"
    assert tags.title == "Title"
    assert tags.album == "Album"
    assert tags.album_artist == "Album Artist"
    assert tags.year == 2021
    assert tags.track_number == 15
    assert tags.disc_number == 1
    assert not any(item.kind is CatalogDiagnosticKind.INVALID_TAG for item in result.diagnostics)


def test_embedded_bom_is_removed_from_id3_tags_and_numbers(tmp_path: Path) -> None:
    from mutagen.id3 import TALB, TDRC, TIT2, TPE1, TPOS, TRCK
    from mutagen.mp3 import MP3

    path = write_mp3(tmp_path / "bom.mp3")
    audio = MP3(path)
    audio.add_tags()
    assert audio.tags is not None
    audio.tags.add(TPE1(encoding=3, text=["\ufeffFirst", "Second"]))
    audio.tags.add(TIT2(encoding=3, text=["\ufeffTitle"]))
    audio.tags.add(TALB(encoding=3, text=["\ufeffAlbum"]))
    audio.tags.add(TDRC(encoding=3, text=["2021"]))
    audio.tags.add(TRCK(encoding=3, text=["\ufeff15/15"]))
    audio.tags.add(TPOS(encoding=3, text=["\ufeff1/2"]))
    audio.save()

    result = parse(path)
    assert result.ok and result.metadata is not None
    tags = result.metadata.tags
    assert tags.artist == "First; Second"
    assert tags.title == "Title"
    assert tags.album == "Album"
    assert tags.year == 2021
    assert tags.track_number == 15
    assert tags.disc_number == 1
    assert not any(item.kind is CatalogDiagnosticKind.INVALID_TAG for item in result.diagnostics)


def test_embedded_bom_is_removed_from_vorbis_comments(tmp_path: Path) -> None:
    path = write_flac(
        tmp_path / "bom.flac",
        comments=("artist=\ufeffArtist", "title=\ufeffTitle", "date=\ufeff2021", "tracknumber=\ufeff3/12"),
    )
    result = parse(path)
    assert result.ok and result.metadata is not None
    tags = result.metadata.tags
    assert tags.artist == "Artist"
    assert tags.title == "Title"
    assert tags.year == 2021
    assert tags.track_number == 3
    assert not any(item.kind is CatalogDiagnosticKind.INVALID_TAG for item in result.diagnostics)


def test_detect_format_uses_mime_fallback_and_rejects_unknown() -> None:
    class FakeAudio:
        mime = ("audio/mp4",)

    assert detect_format(FakeAudio(), "file.bin") is TrackFormat.AAC

    class UnknownAudio:
        mime: tuple[str, ...] = ()

    assert detect_format(UnknownAudio(), "file.bin") is None
