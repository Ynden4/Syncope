"""Shared strict JSON encoding with an explicit per-codec policy."""

from __future__ import annotations

import json
from typing import Any


def dumps_json(
    value: Any,
    *,
    ensure_ascii: bool,
    sort_keys: bool,
    separators: tuple[str, str],
    allow_nan: bool,
) -> str:
    """Encode JSON without choosing a global ascii/ordering policy."""
    return json.dumps(
        value,
        ensure_ascii=ensure_ascii,
        sort_keys=sort_keys,
        separators=separators,
        allow_nan=allow_nan,
    )


__all__ = ["dumps_json"]
