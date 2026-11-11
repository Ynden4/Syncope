"""Masking of explicitly supplied secret values in formatted log text.

The redactor is an additional defence only: callers must still avoid logging
credentials or pairing codes. Values are matched longest-first in a single
regular-expression pass so a replacement is never matched again and a long
secret cannot be partially shadowed by a shorter one.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

REDACTED = "[REDACTED]"


class Redactor:
    """Replace explicitly supplied non-empty secret values with `[REDACTED]`."""

    __slots__ = ("_count", "_pattern")

    def __init__(self, values: Iterable[str]) -> None:
        unique = {value for value in values if isinstance(value, str) and value}
        ordered = sorted(unique, key=len, reverse=True)
        self._pattern = re.compile("|".join(re.escape(value) for value in ordered)) if ordered else None
        self._count = len(ordered)

    def redact(self, text: str) -> str:
        """Return `text` with every configured secret value masked."""
        if self._pattern is None:
            return text
        return self._pattern.sub(REDACTED, text)

    def __repr__(self) -> str:
        return f"Redactor(values={self._count})"


__all__ = ["REDACTED", "Redactor"]
