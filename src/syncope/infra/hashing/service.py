"""Deterministic SHA-256 hashing for catalog observations (ADR-0027).

The fast hash covers `min(size, prefix_bytes)`; `None` means the whole file.
The full hash covers every byte. When the fast pass already read the whole
file, its digest is reused instead of reading the file twice.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import BinaryIO

from syncope.domain.catalog.models import HashOutcome
from syncope.domain.tracks.models import FileHash


def _digest(stream: BinaryIO, limit: int | None, chunk_bytes: int) -> tuple[str, int]:
    hasher = hashlib.sha256()
    remaining = limit
    total = 0
    while remaining is None or remaining > 0:
        wanted = chunk_bytes if remaining is None else min(chunk_bytes, remaining)
        chunk = stream.read(wanted)
        if not chunk:
            break
        hasher.update(chunk)
        total += len(chunk)
        if remaining is not None:
            remaining -= len(chunk)
    return hasher.hexdigest(), total


def compute_hashes(
    stream: BinaryIO,
    *,
    size: int,
    fast_hash_bytes: int | None,
    full_hash_enabled: bool,
    chunk_bytes: int = 1024 * 1024,
) -> HashOutcome:
    """Compute the configured fast/full digests from one seekable stream."""
    if type(size) is not int or size < 0:
        raise ValueError("size must be a non-negative integer")
    if chunk_bytes <= 0:
        raise ValueError("chunk_bytes must be positive")
    prefix = fast_hash_bytes
    fast_limit = size if prefix is None else min(size, prefix)
    fast_digest, fast_count = _digest(stream, fast_limit, chunk_bytes)
    fast = FileHash(
        digest=fast_digest,
        hashed_bytes=fast_count,
        prefix_bytes=prefix,
    )
    if not full_hash_enabled:
        return HashOutcome(fast=fast)
    if prefix is None or prefix >= size:
        return HashOutcome(
            fast=fast,
            full=FileHash(digest=fast_digest, hashed_bytes=fast_count, prefix_bytes=None),
        )
    stream.seek(0)
    full_digest, full_count = _digest(stream, None, chunk_bytes)
    return HashOutcome(
        fast=fast,
        full=FileHash(digest=full_digest, hashed_bytes=full_count, prefix_bytes=None),
    )


def hash_file(
    path: Path,
    *,
    size: int,
    fast_hash_bytes: int | None,
    full_hash_enabled: bool,
    chunk_bytes: int = 1024 * 1024,
) -> HashOutcome:
    """Hash a local private file; used for Android temporary pulls."""
    with path.open("rb") as stream:
        return compute_hashes(
            stream,
            size=size,
            fast_hash_bytes=fast_hash_bytes,
            full_hash_enabled=full_hash_enabled,
            chunk_bytes=chunk_bytes,
        )


__all__ = ["compute_hashes", "hash_file"]
