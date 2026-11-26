"""Strict M3U8 rendering and metadata-preserving parsing tests."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from factories.devices import make_android_device, make_root, make_windows_device
from factories.paths import make_location
from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.errors import (
    InvalidM3U8Error,
    InvalidPlaylistPathError,
    TooManyPlaylistEntriesError,
    UnsupportedHlsPlaylistError,
)
from syncope.domain.playlists.paths import resolve_playlist_entry
from syncope.domain.playlists.render import (
    MAX_RENDER_BYTES,
    PlaylistRenderLimitError,
    RenderableEntry,
    UnsupportedPlaylistMetadataError,
    parse_renderable_m3u8,
    render_m3u8,
)


def windows_playlist() -> DeviceLocation:
    return make_location("pc", r"C:\Music\Lists\Mix.m3u8")


def windows_device():
    return make_windows_device()


def test_parse_associates_single_extinf_across_blank_lines() -> None:
    data = (
        b"\xef\xbb\xbf#EXTM3U\r\n#EXTINF:123,Artist - Title\r\n\r\n"
        b"C:\\Music\\Album\\one.flac\r\n#EXTINF:0,Second\r\nC:\\Music\\Album\\two.flac\r\n"
    )
    lines = parse_renderable_m3u8(data, max_entries=10)
    assert [line.location for line in lines] == [
        r"C:\Music\Album\one.flac",
        r"C:\Music\Album\two.flac",
    ]
    assert [line.extinf for line in lines] == ["#EXTINF:123,Artist - Title", "#EXTINF:0,Second"]
    assert [line.line_number for line in lines] == [4, 6]


def test_parse_accepts_playlist_without_header() -> None:
    lines = parse_renderable_m3u8(b"C:\\Music\\Album\\one.flac\n", max_entries=10)
    assert len(lines) == 1
    assert lines[0].extinf is None


@pytest.mark.parametrize(
    "data",
    [
        b"#EXTINF:1,A\n#EXTINF:2,B\nC:\\Music\\a.flac\n",
        b"C:\\Music\\a.flac\n#EXTINF:1,A\n",
        b"#EXTM3U\n#EXTINF:1,A\nC:\\Music\\a.flac\n#EXTM3U\n",
        b"#PLAYLIST:Something\nC:\\Music\\a.flac\n",
        b"#EXTM3U\n#EXTM3U\n",
        b"#EXTINF:1,A\n# comment\nC:\\Music\\a.flac\n",
    ],
)
def test_parse_rejects_unsupported_or_orphan_metadata(data: bytes) -> None:
    with pytest.raises(UnsupportedPlaylistMetadataError):
        parse_renderable_m3u8(data, max_entries=10)


def test_parse_rejects_hls_manifest() -> None:
    with pytest.raises(UnsupportedHlsPlaylistError):
        parse_renderable_m3u8(b"#EXTM3U\n#EXT-X-ENDLIST\n", max_entries=10)


def test_parse_rejects_control_characters_in_metadata_and_paths() -> None:
    with pytest.raises(UnsupportedPlaylistMetadataError):
        parse_renderable_m3u8(b"#EXTINF:1,A\x01B\nC:\\Music\\a.flac\n", max_entries=10)
    with pytest.raises(InvalidPlaylistPathError):
        parse_renderable_m3u8(b"C:\\Music\\a\x01.flac\n", max_entries=10)


def test_parse_enforces_entry_and_byte_limits() -> None:
    with pytest.raises(TooManyPlaylistEntriesError):
        parse_renderable_m3u8(b"a\nb\nc\n", max_entries=2)
    with pytest.raises(PlaylistRenderLimitError):
        parse_renderable_m3u8(b"x" * (MAX_RENDER_BYTES + 1), max_entries=10)


def test_parse_keeps_a_valid_empty_playlist() -> None:
    assert parse_renderable_m3u8(b"#EXTM3U\n", max_entries=10) == ()
    assert parse_renderable_m3u8(b"", max_entries=10) == ()


def test_render_empty_playlist_is_header_only() -> None:
    assert render_m3u8(windows_device(), windows_playlist(), ()) == b"#EXTM3U\n"


def test_render_uses_native_absolute_paths_and_preserves_extinf() -> None:
    entries = (
        RenderableEntry(
            location=make_location("pc", "C:/Music/Album/one.flac"),
            extinf="#EXTINF:123,Artist - Title",
        ),
        RenderableEntry(location=make_location("pc", r"C:\Music\Album\two.flac")),
    )
    output = render_m3u8(windows_device(), windows_playlist(), entries)
    assert output == (
        b"#EXTM3U\n"
        b"#EXTINF:123,Artist - Title\n"
        b"C:\\Music\\Album\\one.flac\n"
        b"C:\\Music\\Album\\two.flac\n"
    )
    assert not output.startswith(b"\xef\xbb\xbf")
    assert output.endswith(b"\n")


def test_render_supports_unicode_and_whitespace_in_names() -> None:
    entries = (
        RenderableEntry(location=make_location("pc", r"C:\Music\Álbum\Ünicode - file name.flac")),
        RenderableEntry(location=make_location("pc", r"C:\Music\Album\Leading space.flac")),
    )
    output = render_m3u8(windows_device(), windows_playlist(), entries)
    assert r"C:\Music\Álbum\Ünicode - file name.flac".encode() in output
    assert br"C:\Music\Album\Leading space.flac" in output
    parsed = parse_renderable_m3u8(output, max_entries=10)
    assert [line.location for line in parsed] == [
        r"C:\Music\Álbum\Ünicode - file name.flac",
        r"C:\Music\Album\Leading space.flac",
    ]


def test_render_preserves_repeats_and_ordered_round_trip() -> None:
    first = make_location("pc", r"C:\Music\Album\one.flac")
    second = make_location("pc", r"C:\Music\Album\two.flac")
    entries = (
        RenderableEntry(location=first, extinf="#EXTINF:1,A"),
        RenderableEntry(location=second),
        RenderableEntry(location=first, extinf="#EXTINF:2,B"),
    )
    output = render_m3u8(windows_device(), windows_playlist(), entries)
    parsed = parse_renderable_m3u8(output, max_entries=10)
    resolved = [
        resolve_playlist_entry(line.location, device=windows_device(), playlist_location=windows_playlist())
        for line in parsed
    ]
    assert [location.raw_path for location in resolved] == [
        r"C:\Music\Album\one.flac",
        r"C:\Music\Album\two.flac",
        r"C:\Music\Album\one.flac",
    ]
    assert [line.extinf for line in parsed] == ["#EXTINF:1,A", None, "#EXTINF:2,B"]


def test_render_supports_separately_nested_roots() -> None:
    device = make_windows_device(
        roots=(make_root(r"C:\Music"), make_root(r"C:\Music\Lists", slot="lists")),
    )
    playlist = make_location("pc", r"C:\Music\Lists\Mix.m3u8")
    entries = (
        RenderableEntry(location=make_location("pc", r"C:\Music\Album\one.flac")),
        RenderableEntry(location=make_location("pc", r"C:\Music\Lists\Album\two.flac")),
    )
    output = render_m3u8(device, playlist, entries)
    assert b"C:\\Music\\Album\\one.flac" in output
    assert b"C:\\Music\\Lists\\Album\\two.flac" in output


def test_render_android_alias_maps_to_configured_primary_storage() -> None:
    device = make_android_device()
    playlist = make_location("phone", "/storage/emulated/0/Music/Mix.m3u8")
    output = render_m3u8(
        device,
        playlist,
        (RenderableEntry(location=make_location("phone", "/sdcard/Music/One.flac")),),
    )
    assert b"/storage/emulated/0/Music/One.flac" in output


def test_alias_only_android_never_maps_another_emulated_user() -> None:
    device = make_android_device(roots=(make_root("/sdcard/Music"),))
    playlist = make_location("phone", "/sdcard/Music/Mix.m3u8")
    output = render_m3u8(
        device,
        playlist,
        (RenderableEntry(location=make_location("phone", "/storage/emulated/0/Music/One.flac")),),
    )
    assert b"/sdcard/Music/One.flac" in output
    with pytest.raises(InvalidPlaylistPathError):
        render_m3u8(
            device,
            playlist,
            (RenderableEntry(location=make_location("phone", "/storage/emulated/10/Music/One.flac")),),
        )


def test_render_rejects_foreign_or_excluded_locations() -> None:
    device = make_windows_device(excluded=(make_root(r"C:\Music\Private"),))
    with pytest.raises(InvalidPlaylistPathError):
        render_m3u8(
            device,
            make_location("pc", r"C:\Music\Private\Mix.m3u8"),
            (),
        )
    with pytest.raises(InvalidPlaylistPathError):
        render_m3u8(
            device,
            windows_playlist(),
            (RenderableEntry(location=make_location("other", r"C:\Music\Album\one.flac")),),
        )
    with pytest.raises(InvalidPlaylistPathError):
        render_m3u8(
            device,
            windows_playlist(),
            (RenderableEntry(location=make_location("pc", r"C:\Music\Private\one.flac")),),
        )


def test_render_rejects_other_playlist_formats_and_bad_extinf() -> None:
    with pytest.raises(InvalidPlaylistPathError):
        render_m3u8(
            windows_device(),
            make_location("pc", r"C:\Music\Lists\Mix.m3u"),
            (),
        )
    with pytest.raises(UnsupportedPlaylistMetadataError):
        render_m3u8(
            windows_device(),
            windows_playlist(),
            (RenderableEntry(location=make_location("pc", r"C:\Music\Album\one.flac"), extinf="#EXTINF:1\n"),),
        )
    with pytest.raises(UnsupportedPlaylistMetadataError):
        render_m3u8(
            windows_device(),
            windows_playlist(),
            (
                RenderableEntry(
                    location=make_location("pc", r"C:\Music\Album\one.flac"),
                    extinf="#HLS:something",
                ),
            ),
        )


def test_render_rejects_oversized_output() -> None:
    huge = "a" * (MAX_RENDER_BYTES + 1)
    with pytest.raises(PlaylistRenderLimitError):
        render_m3u8(
            windows_device(),
            windows_playlist(),
            (RenderableEntry(location=DeviceLocation(DeviceId("pc"), rf"C:\Music\{huge}.flac")),),
        )


@dataclass(frozen=True, slots=True)
class _OccurrenceLike:
    location: DeviceLocation
    extinf: str | None


def test_render_accepts_structural_occurrence_objects() -> None:
    occurrence = _OccurrenceLike(location=make_location("pc", r"C:\Music\Album\one.flac"), extinf=None)
    output = render_m3u8(windows_device(), windows_playlist(), (occurrence,))
    assert output == b"#EXTM3U\nC:\\Music\\Album\\one.flac\n"


def test_parse_entry_limit_must_be_a_positive_int() -> None:
    with pytest.raises(InvalidM3U8Error):
        parse_renderable_m3u8(b"", max_entries=0)
    with pytest.raises(InvalidM3U8Error):
        parse_renderable_m3u8(b"", max_entries=True)
