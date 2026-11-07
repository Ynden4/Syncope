"""Small helpers shared by SQL repositories."""

from collections.abc import Iterator, Sequence
from typing import TypeVar

T = TypeVar("T")

CHUNK_SIZE = 500


def chunks[T](items: Sequence[T], size: int = CHUNK_SIZE) -> Iterator[Sequence[T]]:
    """Yield consecutive slices bounded for SQLite's variable limit."""
    for start in range(0, len(items), size):
        yield items[start : start + size]
