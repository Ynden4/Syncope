"""Deterministic fast/full hashing and reuse semantics."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path

from syncope.infra.hashing.service import compute_hashes, hash_file


def test_fast_hash_covers_configured_prefix() -> None:
    data = b"abcdefghij"
    outcome = compute_hashes(
        io.BytesIO(data),
        size=len(data),
        fast_hash_bytes=4,
        full_hash_enabled=False,
    )
    assert outcome.fast is not None
    assert outcome.fast.digest == hashlib.sha256(data[:4]).hexdigest()
    assert outcome.fast.hashed_bytes == 4
    assert outcome.fast.prefix_bytes == 4
    assert outcome.full is None


def test_fast_hash_none_covers_whole_file_and_reuses_digest_for_full() -> None:
    data = b"abcdefghij"
    outcome = compute_hashes(
        io.BytesIO(data),
        size=len(data),
        fast_hash_bytes=None,
        full_hash_enabled=True,
    )
    digest = hashlib.sha256(data).hexdigest()
    assert outcome.fast is not None and outcome.full is not None
    assert outcome.fast.digest == digest and outcome.full.digest == digest
    assert outcome.full.prefix_bytes is None


def test_full_hash_reads_whole_file_after_prefix() -> None:
    data = b"abcdefghij"
    outcome = compute_hashes(
        io.BytesIO(data),
        size=len(data),
        fast_hash_bytes=3,
        full_hash_enabled=True,
    )
    assert outcome.fast is not None and outcome.full is not None
    assert outcome.fast.digest == hashlib.sha256(data[:3]).hexdigest()
    assert outcome.full.digest == hashlib.sha256(data).hexdigest()
    assert outcome.full.hashed_bytes == len(data)


def test_hash_file_matches_stream(tmp_path: Path) -> None:
    path = tmp_path / "payload.bin"
    path.write_bytes(b"payload")
    outcome = hash_file(path, size=7, fast_hash_bytes=2, full_hash_enabled=True)
    assert outcome.fast is not None and outcome.fast.digest == hashlib.sha256(b"pa").hexdigest()
    assert outcome.full is not None and outcome.full.digest == hashlib.sha256(b"payload").hexdigest()
