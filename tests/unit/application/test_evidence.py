"""Neutral evidence API: exact observation, hashing budget and typed failures."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from factories.deletion import NOW, FakeDeletionDevice
from factories.devices import make_root, make_windows_device
from factories.paths import make_location
from syncope.application import evidence
from syncope.application.errors import SyncEvidenceError, SyncHashError
from syncope.application.evidence import HashingBudget, TransportEvidenceReader, full_sha256
from syncope.domain.devices.models import DeviceKind

_EXISTING = r"C:\Music\Artist\song.mp3"
_MISSING = r"C:\Music\Artist\missing.mp3"


def _transport():
    pc = make_windows_device(roots=(make_root(r"C:\Music", "music"),))
    transport = FakeDeletionDevice("pc", DeviceKind.WINDOWS, pc.roots)
    return pc, transport


async def test_observe_returns_exact_presence_and_proven_absence() -> None:
    pc, transport = _transport()
    data = b"payload"
    modified_at = NOW + timedelta(seconds=5)
    transport.put(make_location("pc", _EXISTING), data, modified_at)

    observed = await TransportEvidenceReader().observe(
        transport,
        pc,
        (make_location("pc", _EXISTING), make_location("pc", _MISSING)),
    )

    assert len(observed) == 2
    present = observed[0]
    assert present is not None
    assert present.location == make_location("pc", _EXISTING)
    assert present.size == len(data)
    assert present.modified_at == modified_at
    assert present.sha256 is None
    assert observed[1] is None


async def test_observe_incomplete_snapshot_is_an_error_not_absence() -> None:
    pc, transport = _transport()
    transport.incomplete = True
    with pytest.raises(SyncEvidenceError):
        await TransportEvidenceReader().observe(transport, pc, (make_location("pc", _MISSING),))


async def test_observe_rejects_foreign_device() -> None:
    pc, transport = _transport()
    with pytest.raises(SyncEvidenceError):
        await TransportEvidenceReader().observe(transport, pc, (make_location("phone", _EXISTING),))


def test_hashing_budget_limits_file_and_plan_and_spends_failed_reservations() -> None:
    budget = HashingBudget(max_file_bytes=10, max_plan_bytes=15)
    budget.reserve(10)
    assert budget.spent_bytes == 10
    assert not budget.exhausted
    with pytest.raises(SyncHashError):
        budget.reserve(6)
    assert budget.spent_bytes == 10
    with pytest.raises(SyncHashError):
        budget.reserve(11)
    with pytest.raises(SyncHashError):
        budget.reserve(-1)
    with pytest.raises(SyncHashError):
        budget.reserve(1.5)  # type: ignore[arg-type]


async def test_full_sha256_matches_bytes() -> None:
    pc, transport = _transport()
    data = b"0123456789abcdef"
    location = make_location("pc", _EXISTING)
    transport.put(location, data, NOW)

    digest = await full_sha256(
        transport,
        pc,
        location,
        size=len(data),
        modified_at=NOW,
        budget=HashingBudget(),
    )

    assert digest == hashlib.sha256(data).hexdigest()


async def test_full_sha256_missing_file_is_typed_error() -> None:
    pc, transport = _transport()
    with pytest.raises(SyncHashError):
        await full_sha256(
            transport,
            pc,
            make_location("pc", _MISSING),
            size=1,
            modified_at=NOW,
            budget=HashingBudget(),
        )


async def test_full_sha256_size_mismatch_is_typed_error() -> None:
    pc, transport = _transport()
    data = b"0123456789"
    location = make_location("pc", _EXISTING)
    transport.put(location, data, NOW)
    with pytest.raises(SyncHashError):
        await full_sha256(
            transport,
            pc,
            location,
            size=len(data) - 1,
            modified_at=NOW,
            budget=HashingBudget(),
        )


async def test_full_sha256_timestamp_mismatch_is_typed_error() -> None:
    pc, transport = _transport()
    data = b"0123456789"
    location = make_location("pc", _EXISTING)
    transport.put(location, data, NOW)
    with pytest.raises(SyncHashError):
        await full_sha256(
            transport,
            pc,
            location,
            size=len(data),
            modified_at=datetime(2020, 1, 1, tzinfo=UTC),
            budget=HashingBudget(),
        )


def test_error_identity_is_shared_with_catalog_ports() -> None:
    from syncope.application.errors import SyncEvidenceError as ApplicationEvidenceError

    assert evidence.SyncEvidenceError is ApplicationEvidenceError
    assert issubclass(SyncHashError, ApplicationEvidenceError)
