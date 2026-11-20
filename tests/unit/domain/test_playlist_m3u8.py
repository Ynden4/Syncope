"""Strict M3U8 parsing tests (playlist ingestion slice)."""

from __future__ import annotations

import pytest

from syncope.domain.playlists.errors import (
    InvalidPlaylistEncodingError,
    InvalidPlaylistPathError,
    TooManyPlaylistEntriesError,
    UnsupportedHlsPlaylistError,
)
from syncope.domain.playlists.m3u8 import parse_m3u8


def test_bom_crlf_and_missing_header_are_accepted() -> None:
    data = b"\xef\xbb\xbfC:\\Music\\a.mp3\r\n#EXTM3U\r\nC:\\Music\\b.mp3\r\n"
    entries = parse_m3u8(data, max_entries=10)
    assert [(item.line_number, item.text) for item in entries] == [
        (1, "C:\\Music\\a.mp3"),
        (3, "C:\\Music\\b.mp3"),
    ]


def test_unicode_and_significant_spaces_are_preserved() -> None:
    entries = parse_m3u8("  Music/файл .mp3  \n".encode(), max_entries=10)
    assert entries[0].text == "  Music/файл .mp3  "


def test_comments_and_blank_lines_do_not_count_as_entries() -> None:
    data = b"\n  \t\n#EXTINF:123,Artist\n  # comment\nsong.mp3\n"
    entries = parse_m3u8(data, max_entries=1)
    assert [(item.line_number, item.text) for item in entries] == [(5, "song.mp3")]


def test_empty_file_and_only_comments_are_a_valid_empty_playlist() -> None:
    assert parse_m3u8(b"", max_entries=10) == ()
    assert parse_m3u8(b"#EXTM3U\n#EXTINF:1,Title\n", max_entries=10) == ()


def test_control_character_in_a_path_is_rejected_without_splitting_the_line() -> None:
    with pytest.raises(InvalidPlaylistPathError):
        parse_m3u8(b"song\x01.mp3\nnext.mp3\n", max_entries=10)


def test_hls_directive_rejects_the_whole_file_even_after_a_valid_line() -> None:
    with pytest.raises(UnsupportedHlsPlaylistError):
        parse_m3u8(b"song.mp3\n#EXT-X-ENDLIST\n", max_entries=10)


def test_invalid_utf8_is_rejected() -> None:
    with pytest.raises(InvalidPlaylistEncodingError):
        parse_m3u8(b"\xff\xfeC:\\Music\\a.mp3\n", max_entries=10)


def test_entry_limit_is_exact_and_comments_do_not_consume_it() -> None:
    assert len(parse_m3u8(b"a\nb\n", max_entries=2)) == 2
    with pytest.raises(TooManyPlaylistEntriesError):
        parse_m3u8(b"a\nb\nc\n", max_entries=2)


def test_lf_inside_a_control_character_does_not_create_a_line_boundary() -> None:
    data = b"a\x0bb\nc\n"
    with pytest.raises(InvalidPlaylistPathError):
        parse_m3u8(data, max_entries=10)
