"""Deterministic normalization and bounded fuzzy comparison for built-in rules."""

from __future__ import annotations

import math
import unicodedata


def normalize_comparison_text(value: str | None) -> str | None:
    """NFKC, casefold and collapse whitespace; blank values mean "missing"."""
    if value is None:
        return None
    normalized = unicodedata.normalize("NFKC", value).casefold()
    collapsed = " ".join(normalized.split())
    return collapsed or None


def normalize_filename(value: str, *, case_sensitive: bool, strip_extension: bool) -> str | None:
    """Normalize `Track.filename`; only the last extension is removed."""
    name = value.strip()
    if strip_extension:
        stem, dot, _extension = name.rpartition(".")
        if dot and stem:
            name = stem
    if not case_sensitive:
        name = name.casefold()
    return name or None


def _bounded_distance(left: str, right: str, max_distance: int) -> int | None:
    if abs(len(left) - len(right)) > max_distance:
        return None
    if len(left) < len(right):
        left, right = right, left
    previous = list(range(len(right) + 1))
    for row, left_char in enumerate(left, 1):
        current = [row]
        row_minimum = row
        for column, right_char in enumerate(right, 1):
            cost = 0 if left_char == right_char else 1
            value = min(
                previous[column] + 1,
                current[column - 1] + 1,
                previous[column - 1] + cost,
            )
            current.append(value)
            row_minimum = min(row_minimum, value)
        if row_minimum > max_distance:
            return None
        previous = current
    distance = previous[-1]
    return distance if distance <= max_distance else None


def levenshtein_similarity(left: str, right: str, *, min_similarity: float) -> float | None:
    """Bounded normalized Levenshtein similarity, or `None` below the threshold."""
    if left == right:
        return 1.0
    longest = max(len(left), len(right))
    if longest == 0:
        return 1.0
    max_distance = math.floor((1.0 - min_similarity) * longest + 1e-9)
    distance = _bounded_distance(left, right, max_distance)
    if distance is None:
        return None
    similarity = 1.0 - distance / longest
    return similarity if similarity + 1e-12 >= min_similarity else None


__all__ = ["levenshtein_similarity", "normalize_comparison_text", "normalize_filename"]
