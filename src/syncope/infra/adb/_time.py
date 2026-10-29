"""Integer-only conversion between Android epoch seconds and domain timestamps."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def epoch_to_datetime(seconds: int) -> datetime:
    """Convert integer epoch seconds to an aware UTC datetime without floats."""
    return _EPOCH + timedelta(seconds=seconds)


def datetime_to_epoch_seconds(value: datetime) -> int:
    """Normalize an aware datetime down to whole UTC epoch seconds without floats."""
    delta = value.astimezone(UTC) - _EPOCH
    return delta.days * 86_400 + delta.seconds


def normalize_seconds(value: datetime) -> datetime:
    """Return the whole-second UTC representation used by the Android profile."""
    return epoch_to_datetime(datetime_to_epoch_seconds(value))
