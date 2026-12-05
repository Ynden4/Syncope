"""Neutral targeted evidence and bounded content hashing (ADR-0030).

Absence is only accepted from a complete `LOCATIONS` observation whose scope is
exactly the requested set. Permissions, missing roots, directories, junctions,
malformed results and timeouts are errors, never absence.
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath, PureWindowsPath

from syncope.application.errors import SyncEvidenceError, SyncHashError
from syncope.domain.devices.models import Device, DeviceKind, DeviceRoot, device_path, path_key
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.paths.models import CanonicalPath, DeviceLocation
from syncope.domain.paths.normalize import location_in_root, to_canonical
from syncope.domain.snapshots.models import SnapshotScopeKind
from syncope.domain.sync.models import FileEvidence

MAX_EVIDENCE_BATCH = 128
HASH_CHUNK_BYTES = 1024 * 1024
MAX_FILE_HASH_BYTES = 512 * 1024 * 1024
MAX_PLAN_HASH_BYTES = 2 * 1024 * 1024 * 1024
MAX_HASH_SECONDS = 120.0


@dataclass(slots=True)
class HashingBudget:
    """Monotonic dry-plan hashing budget shared by all files of one plan."""

    max_file_bytes: int = MAX_FILE_HASH_BYTES
    max_plan_bytes: int = MAX_PLAN_HASH_BYTES
    max_seconds: float = MAX_HASH_SECONDS
    spent_bytes: int = 0

    def reserve(self, size: int) -> None:
        """Reserve bytes before hashing; a failed hash still spends its budget."""
        if type(size) is not int or size < 0:
            raise SyncHashError("invalid hash reservation size")
        if size > self.max_file_bytes:
            raise SyncHashError("file exceeds the per-file hash budget")
        if self.spent_bytes + size > self.max_plan_bytes:
            raise SyncHashError("plan exceeds the total hash budget")
        self.spent_bytes += size

    @property
    def exhausted(self) -> bool:
        return self.spent_bytes >= self.max_plan_bytes


class TransportEvidenceReader:
    """Read exact file facts through `take_snapshot_for` with strict coverage."""

    async def observe(
        self,
        transport: BaseDevice,
        expected: Device,
        locations: tuple[DeviceLocation, ...],
    ) -> tuple[FileEvidence | None, ...]:
        if transport.device_id != expected.device_id:
            raise SyncEvidenceError("evidence transport belongs to another device")
        grouped: dict[tuple[str, str], list[DeviceLocation]] = {}
        canonical_by_key: dict[str, CanonicalPath] = {}
        for location in locations:
            if not isinstance(location, DeviceLocation) or location.device_id != expected.device_id:
                raise SyncEvidenceError("evidence location belongs to another device")
            canonical = to_canonical(location, expected)
            if canonical is None:
                raise SyncEvidenceError(f"evidence location is outside managed roots: {location.raw_path!r}")
            root = _owning_root(expected, canonical)
            if root is None:
                raise SyncEvidenceError(f"evidence location has no exact configured root: {location.raw_path!r}")
            try:
                location_in_root(canonical, expected, root)
            except Exception as exc:  # domain refusal, not an absence
                raise SyncEvidenceError(f"evidence location is not a safe file target: {location.raw_path!r}") from exc
            key = path_key(expected.kind, location.raw_path)
            canonical_by_key[key] = canonical
            grouped.setdefault((expected.device_id.value, root.raw), []).append(location)

        found: dict[str, FileEvidence] = {}
        for (_device, _root), group in sorted(grouped.items()):
            for start in range(0, len(group), MAX_EVIDENCE_BATCH):
                chunk = tuple(group[start : start + MAX_EVIDENCE_BATCH])
                try:
                    result = await transport.take_snapshot_for(chunk)
                except Exception as exc:
                    raise SyncEvidenceError(
                        f"targeted observation failed for {len(chunk)} location(s): {type(exc).__name__}"
                    ) from exc
                snapshot = result.snapshot
                if (
                    snapshot.device_id != expected.device_id
                    or snapshot.kind is not expected.kind
                    or snapshot.scope_kind is not SnapshotScopeKind.LOCATIONS
                    or snapshot.excluded
                    or not snapshot.complete
                    or result.issues
                ):
                    raise SyncEvidenceError("targeted observation did not prove complete exact coverage")
                requested = {path_key(expected.kind, location.raw_path) for location in chunk}
                for location in chunk:
                    raw = device_path(expected.kind, location.raw_path)
                    if any(raw.is_relative_to(device_path(expected.kind, root.raw)) for root in expected.excluded):
                        raise SyncEvidenceError("targeted observation requested an excluded location")
                if {path_key(expected.kind, raw) for raw in snapshot.scope} != requested:
                    raise SyncEvidenceError("targeted observation covered a different location set")
                for entry in snapshot.entries:
                    key = path_key(expected.kind, entry.location.raw_path)
                    if key not in requested:
                        raise SyncEvidenceError("targeted observation returned an unrequested location")
                    if key in found:
                        raise SyncEvidenceError("targeted observation returned a duplicate location")
                    canonical = to_canonical(entry.location, expected)
                    if canonical is None or canonical != canonical_by_key.get(key):
                        raise SyncEvidenceError("targeted observation changed the canonical identity")
                    found[key] = FileEvidence(
                        location=entry.location,
                        size=entry.size,
                        modified_at=entry.modified_at,
                        sha256=None,
                    )
        return tuple(found.get(path_key(expected.kind, location.raw_path)) for location in locations)


def _owning_root(device: Device, canonical: CanonicalPath) -> DeviceRoot | None:
    """The exact configured root whose canonical identity is `canonical`."""
    for root in device.roots:
        if root.slot != canonical.slot:
            continue
        try:
            location = location_in_root(canonical, device, root)
        except Exception:
            continue
        if to_canonical(location, device) == canonical:
            return root
    return None


async def full_sha256(
    transport: BaseDevice,
    device: Device,
    location: DeviceLocation,
    *,
    size: int,
    modified_at: datetime,
    budget: HashingBudget,
) -> str:
    """Hash exactly `size` bytes with before/after targeted guards.

    A short read, unsupported transport, timeout or changed file is a typed
    error: callers report `content_unverified`, never a preference.
    """
    budget.reserve(size)
    digest = hashlib.sha256()
    read = 0
    try:
        async with asyncio.timeout(budget.max_seconds):
            while read < size:
                wanted = min(HASH_CHUNK_BYTES, size - read)
                chunk = await transport.read_slice(location, read, wanted)
                if not isinstance(chunk, bytes) or len(chunk) != wanted:
                    raise SyncHashError("short or unsupported content read")
                digest.update(chunk)
                read += len(chunk)
    except TimeoutError as exc:
        raise SyncHashError("content hashing exceeded its time budget") from exc
    except SyncHashError:
        raise
    except Exception as exc:
        raise SyncHashError(f"content hashing failed: {type(exc).__name__}") from exc
    if read != size:
        raise SyncHashError("content hashing did not read exactly the observed size")
    after = await TransportEvidenceReader().observe(transport, device, (location,))
    evidence = after[0]
    if evidence is None:
        raise SyncHashError("source disappeared while hashing")
    if evidence.size != size or _seconds(evidence.modified_at) != _seconds(modified_at):
        raise SyncHashError("source changed while hashing")
    return digest.hexdigest()


def _seconds(value: datetime) -> int:
    """Truncate to whole seconds to match Android mtime precision."""
    return int(value.astimezone(UTC).timestamp())


def path_sort_key(kind: DeviceKind, raw: str) -> str:
    """Deterministic platform-aware ordering key for reported paths.

    Windows paths are normalized through `PureWindowsPath` and POSIX paths
    through `PurePosixPath`; `path_key` lowercases only Windows, matching its
    case-insensitive filesystem. The key stabilizes report and ledger order; it
    is not an identity.
    """
    if kind is DeviceKind.WINDOWS:
        return path_key(kind, str(PureWindowsPath(raw)))
    return path_key(kind, str(PurePosixPath(raw)))


__all__ = [
    "HASH_CHUNK_BYTES",
    "MAX_EVIDENCE_BATCH",
    "MAX_FILE_HASH_BYTES",
    "MAX_HASH_SECONDS",
    "MAX_PLAN_HASH_BYTES",
    "HashingBudget",
    "TransportEvidenceReader",
    "full_sha256",
    "path_sort_key",
]
