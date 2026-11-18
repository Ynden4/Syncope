"""Catalog application DTOs: effective policy, pagination and scan outcome (ADR-0027).

The application layer receives a frozen policy built by bootstrap; it never
reads YAML, SQLAlchemy or concrete transports.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass

from syncope.application.errors import InvalidCursorError
from syncope.domain.catalog.models import CatalogDiagnostic
from syncope.domain.tracks.models import Track, TrackId
from syncope.exceptions import DomainError

DEFAULT_CATALOG_LIMIT = 50
MAX_CATALOG_LIMIT = 500


@dataclass(frozen=True, slots=True)
class CatalogHashingPolicy:
    """Effective hashing and temporary-file limits in bytes."""

    fast_hash_bytes: int | None
    full_hash_enabled: bool
    concurrent_workers: int
    read_chunk_bytes: int
    max_cache_bytes: int
    max_file_bytes: int

    def __post_init__(self) -> None:
        if self.fast_hash_bytes is not None and (type(self.fast_hash_bytes) is not int or self.fast_hash_bytes <= 0):
            raise ValueError("fast hash size must be a positive integer or None")
        for name, value in (
            ("concurrent_workers", self.concurrent_workers),
            ("read_chunk_bytes", self.read_chunk_bytes),
            ("max_cache_bytes", self.max_cache_bytes),
            ("max_file_bytes", self.max_file_bytes),
        ):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.max_file_bytes > self.max_cache_bytes:
            raise ValueError("max_file_bytes must not exceed max_cache_bytes")


@dataclass(frozen=True, slots=True)
class CatalogPolicy:
    """Frozen effective policy of one catalog run."""

    audio_extensions: frozenset[str]
    hashing: CatalogHashingPolicy
    batch_size: int = 100

    def __post_init__(self) -> None:
        object.__setattr__(self, "audio_extensions", frozenset(self.audio_extensions))
        if not self.audio_extensions:
            raise ValueError("catalog policy requires at least one audio extension")
        if any(not isinstance(item, str) or not item for item in self.audio_extensions):
            raise ValueError("audio extensions must be non-empty strings")
        if type(self.batch_size) is not int or not 1 <= self.batch_size <= 100:
            raise ValueError("catalog batch size must be between 1 and 100")


@dataclass(frozen=True, slots=True)
class CatalogScanOutcome:
    """Counters and bounded diagnostics returned to the task manager."""

    scanned: int
    eligible: int
    processed: int
    created: int
    updated: int
    skipped: int
    metadata_errors: int
    hash_errors: int
    processing_failures: int
    enumeration_complete: bool
    diagnostics: tuple[CatalogDiagnostic, ...] = ()
    dropped_diagnostics: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        counters = (
            self.scanned,
            self.eligible,
            self.processed,
            self.created,
            self.updated,
            self.skipped,
            self.metadata_errors,
            self.hash_errors,
            self.processing_failures,
            self.dropped_diagnostics,
        )
        if any(type(value) is not int or value < 0 for value in counters):
            raise ValueError("catalog outcome counters must be non-negative integers")
        if not isinstance(self.enumeration_complete, bool):
            raise ValueError("catalog outcome completeness must be a boolean")

    @property
    def complete(self) -> bool:
        """Enumeration and every per-file processing step finished cleanly."""
        return self.enumeration_complete and self.processing_failures == 0 and self.hash_errors == 0


@dataclass(frozen=True, slots=True)
class TrackCursor:
    """Keyset position in the catalog list ordered by stable TrackId ASC."""

    track_id: TrackId

    def encode(self) -> str:
        """Opaque URL-safe cursor text."""
        raw = json.dumps([self.track_id.value]).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii")

    @classmethod
    def decode(cls, text: str) -> TrackCursor:
        """Parse cursor text produced by `encode`."""
        try:
            values = json.loads(base64.urlsafe_b64decode(text.encode("ascii")))
            if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], str):
                raise ValueError("cursor shape is invalid")
            return cls(track_id=TrackId(values[0]))
        except (ValueError, TypeError, binascii.Error, DomainError) as exc:
            raise InvalidCursorError("invalid catalog cursor") from exc


@dataclass(frozen=True, slots=True)
class TrackPage:
    """One page of catalog tracks with an optional continuation cursor."""

    items: tuple[Track, ...]
    next_cursor: TrackCursor | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "items", tuple(self.items))
