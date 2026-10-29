"""Integer timestamp conversion tests for the Android profile."""

from __future__ import annotations

from datetime import UTC, datetime

from syncope.infra.adb._time import datetime_to_epoch_seconds, epoch_to_datetime, normalize_seconds


def test_epoch_zero_round_trips() -> None:
    assert epoch_to_datetime(0) == datetime(1970, 1, 1, tzinfo=UTC)
    assert normalize_seconds(datetime(1970, 1, 1, tzinfo=UTC)) == datetime(1970, 1, 1, tzinfo=UTC)


def test_fractional_timestamps_are_floored_without_float_rounding() -> None:
    value = datetime(2023, 11, 14, 22, 13, 20, 999999, tzinfo=UTC)
    assert datetime_to_epoch_seconds(value) == 1_700_000_000
    assert normalize_seconds(value) == datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)


def test_non_utc_timestamps_are_converted_to_utc_seconds() -> None:
    value = datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC).astimezone()
    assert datetime_to_epoch_seconds(value) == 1_700_000_000
