"""UTC log formatting shared by every output."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


class UtcFormatter(logging.Formatter):
    """Format records with an ISO-8601 UTC timestamp that includes milliseconds."""

    def __init__(self) -> None:
        super().__init__(fmt=LOG_FORMAT, datefmt=None, style="%")

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:  # noqa: N802
        created = datetime.fromtimestamp(record.created, tz=UTC)
        return created.isoformat(timespec="milliseconds").replace("+00:00", "Z")


__all__ = ["LOG_FORMAT", "UtcFormatter"]
