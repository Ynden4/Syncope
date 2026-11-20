"""Immutable values of the music catalog ingestion slice (ADR-0027).

A catalog file observation is a fact about one physical file at one scan: its
location, normalized extension, size and modification time. Metadata parsing
and hashing are separate bounded results so that one failure never fabricates
or erases a track.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from syncope.domain.catalog.errors import InvalidCatalogObservationError
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.tracks.models import FileHash, TrackDuration, TrackTags


class TagMode(StrEnum):
    """How strictly missing and malformed tags are treated (ADR-0028)."""

    STRICT = "strict"
    NORMAL = "normal"
    LENIENT = "lenient"


class AndroidMetadataMode(StrEnum):
    """How Android metadata is obtained (ADR-0028)."""

    FULL = "full"
    PARTIAL = "partial"


class MetadataStatus(StrEnum):
    """Outcome of one metadata parse attempt."""

    PARSED = "parsed"
    UNSUPPORTED = "unsupported"
    NO_AUDIO_STREAM = "no_audio_stream"
    INVALID_DURATION = "invalid_duration"
    MISSING_TAGS = "missing_tags"
    READ_ERROR = "read_error"


class CatalogDiagnosticKind(StrEnum):
    """Stable per-file diagnostic categories."""

    SCAN_ISSUE = "scan_issue"
    UNSUPPORTED_FORMAT = "unsupported_format"
    METADATA_ERROR = "metadata_error"
    INVALID_DURATION = "invalid_duration"
    INVALID_TAG = "invalid_tag"
    MISSING_TAGS = "missing_tags"
    RAW_TAGS_TRUNCATED = "raw_tags_truncated"
    FULL_HASH_SKIPPED = "full_hash_skipped"
    PARTIAL_READ_LIMIT = "partial_read_limit"
    PARTIAL_READ_UNSUPPORTED = "partial_read_unsupported"
    HASH_ERROR = "hash_error"
    SOURCE_CHANGED = "source_changed"
    OVERSIZED_FILE = "oversized_file"
    CACHE_QUOTA = "cache_quota"
    UNSAFE_PATH = "unsafe_path"
    IO_ERROR = "io_error"
    DELETED_TRACK_OBSERVED = "deleted_track_observed"
    LEGACY_MULTI_LOCATION = "legacy_multi_location"


@dataclass(frozen=True, slots=True)
class CatalogDiagnostic:
    """One bounded, user-facing per-file diagnostic."""

    path: str
    kind: CatalogDiagnosticKind
    message: str

    def __post_init__(self) -> None:
        if not isinstance(self.path, str) or not self.path:
            raise InvalidCatalogObservationError("diagnostic path must be a non-empty string")
        if not isinstance(self.kind, CatalogDiagnosticKind):
            raise InvalidCatalogObservationError("diagnostic kind must be a CatalogDiagnosticKind")
        if not isinstance(self.message, str) or not self.message.strip():
            raise InvalidCatalogObservationError("diagnostic message must be a non-empty string")


@dataclass(frozen=True, slots=True)
class AudioMetadata:
    """Recognized audio stream metadata; tags may be empty."""

    tags: TrackTags
    duration: TrackDuration


@dataclass(frozen=True, slots=True)
class MetadataResult:
    """Parsed metadata or an explicit bounded failure reason."""

    status: MetadataStatus
    metadata: AudioMetadata | None = None
    diagnostics: tuple[CatalogDiagnostic, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        if not isinstance(self.status, MetadataStatus):
            raise InvalidCatalogObservationError("metadata status must be a MetadataStatus")
        if self.metadata is not None and not isinstance(self.metadata, AudioMetadata):
            raise InvalidCatalogObservationError("metadata must be AudioMetadata or None")
        if (self.status is MetadataStatus.PARSED) != (self.metadata is not None):
            raise InvalidCatalogObservationError("only parsed metadata may carry a value")

    @property
    def ok(self) -> bool:
        """Whether a track may be created or updated from this result."""
        return self.status is MetadataStatus.PARSED and self.metadata is not None


@dataclass(frozen=True, slots=True)
class HashOutcome:
    """Content hashes with independently reported failures."""

    fast: FileHash | None = None
    full: FileHash | None = None
    diagnostics: tuple[CatalogDiagnostic, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        for name, value in (("fast", self.fast), ("full", self.full)):
            if value is not None and not isinstance(value, FileHash):
                raise InvalidCatalogObservationError(f"{name} hash must be a FileHash or None")

    @property
    def errors(self) -> int:
        """Number of hash failures recorded for this file."""
        return sum(1 for item in self.diagnostics if item.kind is CatalogDiagnosticKind.HASH_ERROR)


@dataclass(frozen=True, slots=True)
class AudioFileObservation:
    """One observed file that passed extension filtering.

    `metadata` is `None` until a reader attempted a parse; its diagnostics stay
    on the observation even when no track is produced.
    """

    location: DeviceLocation
    extension: str
    size: int
    modified_at: datetime
    metadata: MetadataResult | None = None
    fast_hash: FileHash | None = None
    full_hash: FileHash | None = None
    diagnostics: tuple[CatalogDiagnostic, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.location, DeviceLocation):
            raise InvalidCatalogObservationError("catalog observation requires a DeviceLocation")
        extension = self.extension.strip().lower().lstrip(".") if isinstance(self.extension, str) else ""
        if not extension:
            raise InvalidCatalogObservationError("catalog observation extension must not be empty")
        object.__setattr__(self, "extension", extension)
        if type(self.size) is not int or self.size < 0:
            raise InvalidCatalogObservationError("catalog observation size must be a non-negative integer")
        if not isinstance(self.modified_at, datetime) or self.modified_at.utcoffset() is None:
            raise InvalidCatalogObservationError("catalog observation timestamp must be timezone-aware")
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        if self.metadata is not None and not isinstance(self.metadata, MetadataResult):
            raise InvalidCatalogObservationError("metadata must be a MetadataResult or None")
        for name, value in (("fast_hash", self.fast_hash), ("full_hash", self.full_hash)):
            if value is not None and not isinstance(value, FileHash):
                raise InvalidCatalogObservationError(f"{name} must be a FileHash or None")
