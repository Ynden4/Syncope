"""Hashing adapters (ADR-0027)."""

from syncope.infra.hashing.service import compute_hashes, hash_file

__all__ = ["compute_hashes", "hash_file"]
