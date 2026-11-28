"""Shared immutable playlist-plan builders for unit and rendering tests."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import uuid4

from factories.paths import make_location
from syncope.application.playlists.sync.models import (
    AudioGuard,
    DuplicateMode,
    DuplicateOccurrence,
    FrozenPairPlan,
    FrozenPlaylistPlan,
    Issue,
    PairMode,
    PlaylistWrite,
)
from syncope.domain.devices.models import DeviceId
from syncope.domain.sync.models import FileEvidence

CREATED = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def fact(device: str, path: str, payload: bytes = b"audio") -> FileEvidence:
    return FileEvidence(
        location=make_location(device, path),
        size=len(payload),
        modified_at=CREATED,
        sha256=hashlib.sha256(payload).hexdigest(),
    )


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_write(
    *,
    pair_id: str = "pair-1",
    target: FileEvidence | None = None,
    output: str = "#EXTM3U\nC:\\Music\\a.flac\n",
) -> PlaylistWrite:
    return PlaylistWrite(
        pair_id=pair_id,
        target=target or fact("pc", r"C:\Music\Lists\Mix.m3u8"),
        output_utf8=output,
        output_sha256=digest(output),
        entries_before=1,
        entries_after=1,
        merge_removed=0,
        duplicates_removed=0,
    )


def make_pair(
    *,
    pair_id: str = "pair-1",
    mode: PairMode = "bidirectional",
    leader_device_id: DeviceId | None = None,
    left: FileEvidence | None = None,
    right: FileEvidence | None = None,
    left_duplicates: DuplicateMode = "off",
    right_duplicates: DuplicateMode = "off",
    audio_guards: Sequence[AudioGuard] = (),
    issues: Sequence[Issue] = (),
    duplicates: Sequence[DuplicateOccurrence] = (),
) -> FrozenPairPlan:
    return FrozenPairPlan(
        pair_id=pair_id,
        mode=mode,
        leader_device_id=leader_device_id,
        left=left if left is not None else fact("pc", r"C:\Music\Lists\Mix.m3u8"),
        right=right if right is not None else fact("phone", "/storage/emulated/0/Music/Mix.m3u8"),
        left_duplicates=left_duplicates,
        right_duplicates=right_duplicates,
        audio_guards=tuple(audio_guards),
        issues=tuple(issues),
        duplicates=tuple(duplicates),
    )


def make_plan(
    *,
    plan_id: str | None = None,
    created_at: datetime = CREATED,
    left_device_id: DeviceId | None = None,
    right_device_id: DeviceId | None = None,
    requested_pair_id: str | None = None,
    config_fingerprint: str | None = None,
    pairs: Sequence[FrozenPairPlan] | None = None,
    writes: Sequence[PlaylistWrite] = (),
) -> FrozenPlaylistPlan:
    return FrozenPlaylistPlan(
        plan_id=plan_id if plan_id is not None else uuid4().hex,
        created_at=created_at,
        left_device_id=left_device_id if left_device_id is not None else DeviceId("pc"),
        right_device_id=right_device_id if right_device_id is not None else DeviceId("phone"),
        requested_pair_id=requested_pair_id,
        config_fingerprint=config_fingerprint if config_fingerprint is not None else digest("config"),
        pairs=tuple(pairs) if pairs is not None else (make_pair(),),
        writes=tuple(writes),
    )
