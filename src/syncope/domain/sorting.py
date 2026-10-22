"""Shared sorting primitives for query filters."""

from enum import StrEnum


class SortOrder(StrEnum):
    """Direction of sorting."""

    ASCENDING = "ascending"
    DESCENDING = "descending"
