"""Read-only mutagen metadata adapter (ADR-0027).

`mutagen.File` is called on a caller-provided file object. Nothing is written
to the file. Malformed or unsupported content produces a bounded diagnostic
instead of an exception, so one bad file never aborts a catalog run.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from pathlib import PurePath
from typing import Any, BinaryIO

import mutagen
from mutagen.aac import AAC
from mutagen.aiff import AIFF
from mutagen.dsdiff import DSDIFF
from mutagen.dsf import DSF
from mutagen.flac import FLAC
from mutagen.monkeysaudio import MonkeysAudio
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4
from mutagen.oggflac import OggFLAC
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from mutagen.wave import WAVE

from syncope.domain.catalog.models import (
    AudioMetadata,
    CatalogDiagnostic,
    CatalogDiagnosticKind,
    MetadataResult,
    MetadataStatus,
    TagMode,
)
from syncope.domain.tracks.models import (
    RAW_TAGS_MAX_COUNT,
    RAW_TAGS_MAX_JSON_BYTES,
    RAW_TAGS_MAX_VALUE_CHARS,
    RAW_TAGS_MAX_VALUES,
    TrackDuration,
    TrackFormat,
    TrackTags,
)

_YEAR_PATTERN = re.compile(r"(?<!\d)(\d{4})(?!\d)")
_MIME_FORMATS: dict[str, TrackFormat] = {
    "audio/mpeg": TrackFormat.MP3,
    "audio/mp3": TrackFormat.MP3,
    "audio/flac": TrackFormat.FLAC,
    "audio/x-flac": TrackFormat.FLAC,
    "audio/ogg": TrackFormat.OGG,
    "audio/opus": TrackFormat.OPUS,
    "audio/mp4": TrackFormat.AAC,
    "audio/x-m4a": TrackFormat.M4A,
    "audio/x-m4b": TrackFormat.M4B,
    "audio/x-m4r": TrackFormat.M4R,
    "audio/wav": TrackFormat.WAV,
    "audio/x-wav": TrackFormat.WAV,
    "audio/aiff": TrackFormat.AIFF,
    "audio/x-aiff": TrackFormat.AIFF,
    "audio/dsd": TrackFormat.DSD,
    "audio/x-dsd": TrackFormat.DSD,
    "audio/ape": TrackFormat.APE,
}


def _diagnostic(path: str, kind: CatalogDiagnosticKind, message: str) -> CatalogDiagnostic:
    return CatalogDiagnostic(path=path, kind=kind, message=message)


def _failure(status: MetadataStatus, path: str, kind: CatalogDiagnosticKind, message: str) -> MetadataResult:
    return MetadataResult(status=status, diagnostics=(_diagnostic(path, kind, message),))


def _extension(filename: str) -> str:
    return PurePath(filename).suffix.lower().lstrip(".")


def detect_format(audio: Any, filename: str) -> TrackFormat | None:
    """Map a detected mutagen class/container to an existing `TrackFormat`.

    The extension is only a tie-breaker for MP4 containers; the class and codec
    decide the family, so a renamed file is still recognized.
    """
    if isinstance(audio, MP3):
        return TrackFormat.MP3
    if isinstance(audio, FLAC):
        return TrackFormat.FLAC
    if isinstance(audio, OggOpus):
        return TrackFormat.OPUS
    if isinstance(audio, OggVorbis):
        return TrackFormat.OGG
    if isinstance(audio, OggFLAC):
        return TrackFormat.FLAC
    if isinstance(audio, MP4):
        codec = str(getattr(getattr(audio, "info", None), "codec", "")).lower()
        if "alac" in codec:
            return TrackFormat.ALAC
        extension = _extension(filename)
        if extension in {"m4a", "m4b", "m4r"}:
            return TrackFormat(extension)
        return TrackFormat.AAC
    if isinstance(audio, WAVE):
        return TrackFormat.WAV
    if isinstance(audio, AIFF):
        return TrackFormat.AIFF
    if isinstance(audio, (DSF, DSDIFF)):
        return TrackFormat.DSD
    if isinstance(audio, MonkeysAudio):
        return TrackFormat.APE
    if isinstance(audio, AAC):
        return TrackFormat.AAC
    for mime in getattr(audio, "mime", ()) or ():
        mapped = _MIME_FORMATS.get(str(mime).lower())
        if mapped is not None:
            return mapped
    return None


def _clean_text(value: str) -> str:
    """Drop an embedded UTF-8/UTF-16 BOM character; U+FEFF is not tag content.

    Only leading BOMs are removed. Paths and filenames never pass through this
    helper, so physical identity is unaffected.
    """
    return value.strip().lstrip("\ufeff").strip()


def _unwrap(value: object) -> object:
    """Unwrap mutagen frame objects (ID3 `TRCK`, `TPE1`, ...) to their text payload."""
    text = getattr(value, "text", None)
    if text is not None and not isinstance(value, (str, bytes, list, tuple)):
        return text
    return value


def _text_values(value: object) -> list[str]:
    value = _unwrap(value)
    if isinstance(value, str):
        return [_clean_text(value)]
    if isinstance(value, (list, tuple)):
        values: list[str] = []
        for raw_item in value:
            item = _unwrap(raw_item)
            if isinstance(item, str):
                values.append(_clean_text(item))
            elif not isinstance(item, (list, tuple)):
                values.append(_clean_text(str(item)))
        return values
    return [_clean_text(str(value))]


def _has_key(tags: Any, key: str) -> bool:
    """Vorbis/MP4 tag containers reject keys from the other format with ValueError."""
    try:
        return key in tags
    except (ValueError, TypeError, KeyError):
        return False


def _first_text(tags: Any, keys: Sequence[str]) -> str | None:
    for key in keys:
        if _has_key(tags, key):
            try:
                value = tags[key]
            except (ValueError, KeyError):
                continue
            if value is None:
                continue
            values = [item.strip() for item in _text_values(value) if item.strip()]
            if values:
                return "; ".join(values)
    return None


def _year(tags: Any) -> int | None:
    text = _first_text(tags, ("date", "originaldate", "year", "TDRC", "TYER", "\xa9day"))
    if text is None:
        return None
    match = _YEAR_PATTERN.search(text)
    if match is None:
        return None
    value = int(match.group(1))
    return value if value > 0 else None


def _positive_number(value: object) -> int | None:
    value = _unwrap(value)
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value > 0 else None
    if isinstance(value, (list, tuple)):
        if not value:
            return None
        return _positive_number(value[0])
    if isinstance(value, str):
        candidate = _clean_text(value).split("/", 1)[0].strip()
        if not candidate:
            return None
        try:
            parsed = int(candidate)
        except ValueError:
            return None
        return parsed if parsed > 0 else None
    return None


def _number(tags: Any, keys: Sequence[str]) -> tuple[int | None, str | None]:
    """Return the positive number and the raw invalid value, if any."""
    for key in keys:
        if _has_key(tags, key):
            try:
                raw = tags[key]
            except (ValueError, KeyError):
                continue
            if raw is None:
                continue
            texts = _text_values(raw)
            if not texts or all(not item for item in texts):
                continue
            value = _positive_number(raw)
            if value is None:
                return None, "; ".join(texts)
            return value, None
    return None, None


def _raw_tag_values(value: object) -> list[str] | None:
    """Return textual values of a raw tag, or `None` for binary/non-text frames."""
    value = _unwrap(value)
    if isinstance(value, str):
        return [_clean_text(value)]
    if isinstance(value, (list, tuple)):
        values: list[str] = []
        for raw_item in value:
            item = _unwrap(raw_item)
            if not isinstance(item, str):
                return None
            values.append(_clean_text(item))
        return values
    return None


def _raw_tags(tags: Any, path: str) -> tuple[tuple[tuple[str, tuple[str, ...]], ...], CatalogDiagnostic | None]:
    """Collect bounded textual raw tags and report a single truncation diagnostic."""
    items: list[tuple[str, tuple[str, ...]]] = []
    truncated = False
    try:
        keys = list(tags.keys())
    except (TypeError, ValueError):
        keys = []
        truncated = True
    for key in keys:
        if not isinstance(key, str):
            truncated = True
            continue
        if len(items) >= RAW_TAGS_MAX_COUNT:
            truncated = True
            break
        try:
            raw = tags[key]
        except (ValueError, KeyError):
            truncated = True
            continue
        values = _raw_tag_values(raw)
        if values is None:
            truncated = True
            continue
        cleaned = [value for value in values if value]
        if not cleaned:
            continue
        if len(cleaned) > RAW_TAGS_MAX_VALUES:
            cleaned = cleaned[:RAW_TAGS_MAX_VALUES]
            truncated = True
        if any(len(value) > RAW_TAGS_MAX_VALUE_CHARS for value in cleaned):
            cleaned = [value for value in cleaned if len(value) <= RAW_TAGS_MAX_VALUE_CHARS]
            truncated = True
            if not cleaned:
                continue
        candidate = [*items, (key, tuple(cleaned))]
        payload = json.dumps(dict(candidate), ensure_ascii=False).encode("utf-8")
        if len(payload) > RAW_TAGS_MAX_JSON_BYTES:
            truncated = True
            break
        items = candidate
    diagnostic = None
    if truncated:
        diagnostic = _diagnostic(
            path,
            CatalogDiagnosticKind.RAW_TAGS_TRUNCATED,
            "raw tags were truncated or skipped",
        )
    return tuple(items), diagnostic


def _tags(
    audio: Any,
    track_format: TrackFormat,
    path: str,
    tag_mode: TagMode,
) -> tuple[TrackTags, list[CatalogDiagnostic]]:
    container = getattr(audio, "tags", None)
    diagnostics: list[CatalogDiagnostic] = []
    if container is None:
        container = {}
    track_number, invalid_track = _number(container, ("tracknumber", "TRCK", "trkn"))
    disc_number, invalid_disc = _number(container, ("discnumber", "TPOS", "disk"))
    if tag_mode is not TagMode.LENIENT:
        for field, raw in (("track", invalid_track), ("disc", invalid_disc)):
            if raw is not None:
                diagnostics.append(
                    _diagnostic(path, CatalogDiagnosticKind.INVALID_TAG, f"invalid {field} number tag: {raw[:80]}")
                )
    raw_tags: tuple[tuple[str, tuple[str, ...]], ...] = ()
    if tag_mode is TagMode.LENIENT:
        raw_tags, raw_diagnostic = _raw_tags(container, path)
        if raw_diagnostic is not None:
            diagnostics.append(raw_diagnostic)
    bitrate = getattr(getattr(audio, "info", None), "bitrate", None)
    parsed_bitrate = None
    if isinstance(bitrate, (int, float)) and not isinstance(bitrate, bool) and math.isfinite(bitrate) and bitrate > 0:
        parsed_bitrate = int(bitrate)
    return (
        TrackTags(
            artist=_first_text(container, ("artist", "TPE1", "\xa9ART", "ARTIST")),
            title=_first_text(container, ("title", "TIT2", "\xa9nam", "TITLE")),
            album=_first_text(container, ("album", "TALB", "\xa9alb", "ALBUM")),
            album_artist=_first_text(container, ("albumartist", "TPE2", "aART", "ALBUMARTIST")),
            year=_year(container),
            track_number=track_number,
            disc_number=disc_number,
            bitrate=parsed_bitrate,
            format=track_format,
            raw_tags=raw_tags,
        ),
        diagnostics,
    )


def parse_metadata(
    fileobj: BinaryIO,
    *,
    filename: str,
    path: str,
    tag_mode: TagMode = TagMode.NORMAL,
) -> MetadataResult:
    """Parse one audio stream without writing and without raising on bad content."""
    try:
        audio = mutagen.File(fileobj, filename=filename)
    except mutagen.MutagenError as exc:
        return _failure(
            MetadataStatus.READ_ERROR,
            path,
            CatalogDiagnosticKind.METADATA_ERROR,
            f"cannot parse audio metadata ({type(exc).__name__})",
        )
    except (OSError, ValueError, EOFError) as exc:
        return _failure(
            MetadataStatus.READ_ERROR,
            path,
            CatalogDiagnosticKind.METADATA_ERROR,
            f"cannot read audio metadata ({type(exc).__name__})",
        )
    except Exception as exc:
        return _failure(
            MetadataStatus.READ_ERROR,
            path,
            CatalogDiagnosticKind.METADATA_ERROR,
            f"cannot parse audio metadata ({type(exc).__name__})",
        )
    if audio is None:
        return _failure(
            MetadataStatus.UNSUPPORTED,
            path,
            CatalogDiagnosticKind.UNSUPPORTED_FORMAT,
            "unrecognized audio container",
        )
    info = getattr(audio, "info", None)
    length = getattr(info, "length", None)
    if info is None or length is None:
        return _failure(
            MetadataStatus.NO_AUDIO_STREAM,
            path,
            CatalogDiagnosticKind.METADATA_ERROR,
            "file has no recognizable audio stream",
        )
    track_format = detect_format(audio, filename)
    if track_format is None:
        return _failure(
            MetadataStatus.UNSUPPORTED,
            path,
            CatalogDiagnosticKind.UNSUPPORTED_FORMAT,
            f"unsupported detected audio type: {type(audio).__name__}",
        )
    try:
        seconds = float(length)
    except (TypeError, ValueError):
        seconds = math.nan
    if not math.isfinite(seconds) or seconds <= 0:
        return _failure(
            MetadataStatus.INVALID_DURATION,
            path,
            CatalogDiagnosticKind.INVALID_DURATION,
            "audio duration is not a positive finite number",
        )
    duration = TrackDuration(max(1, math.floor(seconds + 0.5)))
    try:
        tags, diagnostics = _tags(audio, track_format, path, tag_mode)
    except Exception as exc:
        return _failure(
            MetadataStatus.READ_ERROR,
            path,
            CatalogDiagnosticKind.METADATA_ERROR,
            f"cannot read audio tags ({type(exc).__name__})",
        )
    if tag_mode is TagMode.STRICT and tags.artist is None and tags.title is None:
        diagnostics.append(
            _diagnostic(path, CatalogDiagnosticKind.MISSING_TAGS, "file has neither artist nor title tag")
        )
        return MetadataResult(status=MetadataStatus.MISSING_TAGS, diagnostics=tuple(diagnostics))
    return MetadataResult(
        status=MetadataStatus.PARSED,
        metadata=AudioMetadata(tags=tags, duration=duration),
        diagnostics=tuple(diagnostics),
    )


__all__ = ["detect_format", "parse_metadata"]
