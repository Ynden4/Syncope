"""Catalog scan task DTOs."""

from __future__ import annotations

import math
from dataclasses import dataclass

from syncope.application.dto.catalog import DEFAULT_ANDROID_METADATA_MAX_BYTES
from syncope.application.dto.tasks.base import MAX_CATALOG_BATCH, MAX_DIAGNOSTICS, TaskDiagnostic
from syncope.application.errors import InvalidTaskDataError
from syncope.domain.catalog.models import AndroidMetadataMode, TagMode
from syncope.domain.devices.models import DeviceId, DeviceKind


@dataclass(frozen=True, slots=True)
class CatalogTaskContext:
    """Effective catalog scan request; no secrets and no device serials."""

    device_id: DeviceId
    device_name: str
    device_kind: DeviceKind
    roots: tuple[tuple[str, str], ...]
    excluded: tuple[tuple[str, str], ...]
    audio_extensions: tuple[str, ...]
    fast_hash_bytes: int | None
    full_hash_enabled: bool
    batch_size: int
    max_cache_bytes: int
    max_file_bytes: int
    fingerprint: str
    scope: str = "library"
    tag_mode: TagMode = TagMode.NORMAL
    android_metadata_mode: AndroidMetadataMode = AndroidMetadataMode.FULL
    android_metadata_max_bytes: int = DEFAULT_ANDROID_METADATA_MAX_BYTES

    def __post_init__(self) -> None:
        object.__setattr__(self, "roots", tuple(self.roots))
        object.__setattr__(self, "excluded", tuple(self.excluded))
        object.__setattr__(self, "audio_extensions", tuple(self.audio_extensions))
        if not self.audio_extensions:
            raise InvalidTaskDataError("catalog context requires at least one audio extension")
        if self.fast_hash_bytes is not None and (type(self.fast_hash_bytes) is not int or self.fast_hash_bytes <= 0):
            raise InvalidTaskDataError("fast hash size must be a positive integer or None")
        for name, value in (
            ("batch_size", self.batch_size),
            ("max_cache_bytes", self.max_cache_bytes),
            ("max_file_bytes", self.max_file_bytes),
            ("android_metadata_max_bytes", self.android_metadata_max_bytes),
        ):
            if type(value) is not int or value <= 0:
                raise InvalidTaskDataError(f"{name} must be a positive integer")
        if self.batch_size > MAX_CATALOG_BATCH:
            raise InvalidTaskDataError(f"batch_size must not exceed {MAX_CATALOG_BATCH}")
        if not isinstance(self.tag_mode, TagMode):
            raise InvalidTaskDataError("tag_mode must be a TagMode")
        if not isinstance(self.android_metadata_mode, AndroidMetadataMode):
            raise InvalidTaskDataError("android_metadata_mode must be an AndroidMetadataMode")


@dataclass(frozen=True, slots=True)
class CatalogTaskProgress:
    """Monotonic catalog counters committed atomically with each track batch."""

    scanned: int = 0
    eligible: int = 0
    processed: int = 0
    created: int = 0
    updated: int = 0
    skipped: int = 0
    metadata_errors: int = 0
    hash_errors: int = 0
    path: str | None = None

    def __post_init__(self) -> None:
        counters = (
            self.scanned,
            self.eligible,
            self.processed,
            self.created,
            self.updated,
            self.skipped,
            self.metadata_errors,
            self.hash_errors,
        )
        if any(type(value) is not int or value < 0 for value in counters):
            raise InvalidTaskDataError("catalog progress counters must be non-negative integers")

    def merged(self, other: CatalogTaskProgress) -> CatalogTaskProgress:
        """Combine two observations so that no counter ever decreases."""
        return CatalogTaskProgress(
            scanned=max(self.scanned, other.scanned),
            eligible=max(self.eligible, other.eligible),
            processed=max(self.processed, other.processed),
            created=max(self.created, other.created),
            updated=max(self.updated, other.updated),
            skipped=max(self.skipped, other.skipped),
            metadata_errors=max(self.metadata_errors, other.metadata_errors),
            hash_errors=max(self.hash_errors, other.hash_errors),
            path=other.path,
        )


@dataclass(frozen=True, slots=True)
class CatalogTaskSummary:
    """Final catalog counters; `complete` means enumeration and processing were clean."""

    scanned: int
    eligible: int
    processed: int
    created: int
    updated: int
    skipped: int
    metadata_errors: int
    hash_errors: int
    complete: bool
    duration_seconds: float
    diagnostics: tuple[TaskDiagnostic, ...] = ()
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
        )
        if any(type(value) is not int or value < 0 for value in counters):
            raise InvalidTaskDataError("catalog summary counters must be non-negative integers")
        if not isinstance(self.complete, bool):
            raise InvalidTaskDataError("summary completeness must be a boolean")
        if self.dropped_diagnostics < 0 or self.duration_seconds < 0 or not math.isfinite(self.duration_seconds):
            raise InvalidTaskDataError("summary duration and dropped count must not be negative")
        if len(self.diagnostics) > MAX_DIAGNOSTICS:
            raise InvalidTaskDataError("too many stored diagnostics")


__all__ = ["CatalogTaskContext", "CatalogTaskProgress", "CatalogTaskSummary"]
