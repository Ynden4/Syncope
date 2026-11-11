"""Rate-limited diagnostics written directly to stderr.

Diagnostics never use `logging`, so a broken handler cannot recurse into the
runtime. Messages carry no record payload; the redactor masks any configured
secret that still appears in the text. A failing stderr is ignored.
"""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable

from syncope.logging._redaction import Redactor

DEFAULT_INTERVAL_SECONDS = 5.0


class Diagnostics:
    """Write redacted, rate-limited messages straight to stderr."""

    __slots__ = ("_clock", "_interval", "_last", "_lock", "_redactor", "_suppressed")

    def __init__(
        self,
        redactor: Redactor,
        *,
        interval: float = DEFAULT_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._redactor = redactor
        self._interval = interval
        self._clock = clock
        self._lock = threading.Lock()
        self._last: dict[str, float] = {}
        self._suppressed: dict[str, int] = {}

    def report(self, kind: str, message: str) -> bool:
        """Emit `message` unless `kind` was reported recently; return whether it was written."""
        now = self._clock()
        with self._lock:
            last = self._last.get(kind)
            if last is not None and now - last < self._interval:
                self._suppressed[kind] = self._suppressed.get(kind, 0) + 1
                return False
            self._last[kind] = now
            suppressed = self._suppressed.pop(kind, 0)
        text = message if not suppressed else f"{message} ({suppressed} similar message(s) suppressed)"
        try:
            text = self._redactor.redact(text)
            stream = sys.stderr
            if stream is None:
                return False
            stream.write(f"syncope logging: {text}\n")
            stream.flush()
        except Exception:
            return False
        return True


__all__ = ["DEFAULT_INTERVAL_SECONDS", "Diagnostics"]
