"""Guarded device I/O used by deletion planning and execution.

Inventory never treats an incomplete scan as proof of absence. Unlink and
playlist rewrite re-observe exact facts immediately before mutation and perform
an independent postcheck. A confirmed absence in a plan is a verify-absence
no-op, never a blind success.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

from syncope.application.deletion.errors import (
    DeletionCoverageUnprovenError,
    DeletionStalePlanError,
)
from syncope.application.deletion.models import (
    DeletionObservation,
    DeletionStepState,
    DeletionTarget,
    PlaylistGuard,
)
from syncope.domain.devices.models import (
    Device,
    DeviceId,
    DeviceKind,
    DeviceRoot,
    RootRole,
    owning_root,
    path_key,
    playlist_roots,
)
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.devices.scan import FilePrecondition, ScanIssue
from syncope.domain.paths.models import DeviceLocation, location_keys
from syncope.domain.playlists.errors import (
    InvalidPlaylistPublishRequestError,
    PlaylistPublishRejected,
    PlaylistPublishUncertain,
)
from syncope.domain.playlists.paths import validate_playlist_location
from syncope.domain.playlists.publish import PlaylistReplaceRequest
from syncope.domain.playlists.render import MAX_RENDER_BYTES
from syncope.domain.sync.models import FileEvidence
from syncope.exceptions import DomainError

if TYPE_CHECKING:
    from syncope.application.evidence import HashingBudget, TransportEvidenceReader
    from syncope.application.playlists.ports import PlaylistReaderFactory
    from syncope.application.playlists.sync.writer import PublisherFactory


class DeletionPublisherProtocol(Protocol):
    async def supports(self, location: DeviceLocation) -> bool: ...

    async def replace(self, request: PlaylistReplaceRequest) -> None: ...


@dataclass(frozen=True, slots=True)
class GuardOutcome:
    """Result of one guarded mutation attempt."""

    state: DeletionStepState
    code: str | None = None
    observation: DeletionObservation | None = None


@dataclass(frozen=True, slots=True)
class PlaylistInventory:
    """Live managed `.m3u8` files and warnings of one device scope."""

    locations: tuple[DeviceLocation, ...] = ()
    warnings: frozenset[str] = frozenset()
    issues: tuple[ScanIssue, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "locations", tuple(self.locations))
        object.__setattr__(self, "warnings", frozenset(self.warnings))
        object.__setattr__(self, "issues", tuple(self.issues))


def _seconds(value: datetime) -> int:
    """Truncate to whole seconds to match Android mtime precision."""
    return int(value.timestamp())


def _same_facts(left: FilePrecondition, right: FilePrecondition, device: Device) -> bool:
    """Compare file facts with the precision each platform reports.

    Windows timestamps are compared exactly; Android transports report whole
    seconds, so exact comparison would reject unchanged files.
    """
    if left.size != right.size:
        return False
    if device.kind is DeviceKind.WINDOWS:
        return left.modified_at == right.modified_at
    return _seconds(left.modified_at) == _seconds(right.modified_at)


class DeletionGuards:
    """Bound to verified leases of one operation; no hidden device discovery."""

    def __init__(
        self,
        devices: Mapping[DeviceId, tuple[object, BaseDevice]],
        reader_factory: PlaylistReaderFactory | None,
        publisher_factory: PublisherFactory | None,
        *,
        hashing: HashingBudget | None = None,
        evidence: TransportEvidenceReader | None = None,
    ) -> None:
        self._devices = devices
        self._reader_factory = reader_factory
        self._publisher_factory = publisher_factory
        if hashing is None:
            from syncope.application.evidence import HashingBudget

            hashing = HashingBudget()
        if evidence is None:
            from syncope.application.evidence import TransportEvidenceReader

            evidence = TransportEvidenceReader()
        self._hashing = hashing
        self._evidence = evidence

    def _entry_device(self, device_id: DeviceId) -> tuple[object, Device, BaseDevice]:
        found = self._devices.get(device_id)
        if found is None:
            raise DeletionCoverageUnprovenError(f"device {device_id.value!r} has no acquired transport")
        entry, transport = found
        device = getattr(entry, "device", None)
        if device is None:
            raise DeletionCoverageUnprovenError(f"device {device_id.value!r} has no descriptor")
        if transport.device_id != device_id:
            raise DeletionCoverageUnprovenError(f"transport for {device_id.value!r} belongs to another device")
        return entry, device, transport

    def descriptor(self, device_id: DeviceId) -> Device:
        """The validated descriptor of an acquired device."""
        _entry, device, _transport = self._entry_device(device_id)
        return device

    def transport(self, device_id: DeviceId) -> BaseDevice:
        """The acquired transport of a device; used only for bounded content hashing."""
        _entry, _device, transport = self._entry_device(device_id)
        return transport

    async def inventory(
        self,
        device_id: DeviceId,
        *,
        allow_offline: bool = False,
        roots: tuple[DeviceRoot, ...] | None = None,
    ) -> PlaylistInventory:
        """Live M3U8 inventory of all playlist roots or a selected pair's roots."""
        _entry, device, transport = self._entry_device(device_id)
        roots = roots if roots is not None else playlist_roots(device)
        if not roots:
            return PlaylistInventory()
        if device.kind is DeviceKind.ANDROID:
            if not hasattr(transport, "take_flat_proof"):
                raise DeletionCoverageUnprovenError(f"device {device_id.value!r} cannot prove a playlist inventory")
            result = await transport.take_flat_proof(roots)
        else:
            result = await transport.take_snapshot()
        snapshot = result.snapshot
        if (
            not snapshot.complete
            or result.issues
            or snapshot.device_id != device.device_id
            or snapshot.kind is not device.kind
            or snapshot.excluded
        ):
            if not allow_offline:
                raise DeletionCoverageUnprovenError(f"playlist inventory of {device_id.value!r} is incomplete")
            return PlaylistInventory(
                warnings=frozenset({"playlist_scope_incomplete"}),
                issues=tuple(result.issues),
            )
        requested = {path_key(device.kind, root.raw) for root in roots}
        covered = {path_key(device.kind, raw) for raw in snapshot.scope}
        if not requested <= covered:
            if not allow_offline:
                raise DeletionCoverageUnprovenError(
                    f"playlist inventory of {device_id.value!r} did not cover selected roots"
                )
            return PlaylistInventory(warnings=frozenset({"playlist_scope_incomplete"}))
        locations: list[DeviceLocation] = []
        for item in snapshot.entries:
            location = item.location
            if not location.raw_path.lower().endswith(".m3u8"):
                continue
            root = owning_root(device, location.raw_path)
            if root is None or RootRole.PLAYLISTS not in root.roles:
                continue
            try:
                validate_playlist_location(device, location)
            except DomainError as exc:
                raise DeletionCoverageUnprovenError(
                    f"playlist object cannot be safely covered: {location.raw_path!r}"
                ) from exc
            locations.append(location)
        ordered = tuple(sorted(locations, key=lambda item: (item.device_id.value, location_keys(item).path_key)))
        return PlaylistInventory(locations=ordered)

    async def observe(
        self,
        device_id: DeviceId,
        locations: tuple[DeviceLocation, ...],
    ) -> tuple[FileEvidence | None, ...]:
        """Exact observation; incomplete coverage is an error, never absence."""
        _entry, device, transport = self._entry_device(device_id)
        try:
            evidence = await self._evidence.observe(transport, device, locations)
        except Exception as exc:
            raise DeletionCoverageUnprovenError(f"cannot prove exact file facts on {device_id.value!r}") from exc
        return tuple(
            None
            if item is None
            else FileEvidence(location=item.location, size=item.size, modified_at=item.modified_at, sha256=None)
            for item in evidence
        )

    async def read_guard(
        self,
        device_id: DeviceId,
        location: DeviceLocation,
    ) -> tuple[DeletionTarget, bytes]:
        """Read and hash one playlist copy through the guarded reader."""
        entry, _device, transport = self._entry_device(device_id)
        if self._reader_factory is None:
            raise DeletionCoverageUnprovenError("playlist byte reader is unavailable")
        current = (await self.observe(device_id, (location,)))[0]
        if current is None:
            raise DeletionStalePlanError(f"playlist disappeared during planning: {location.raw_path!r}")
        if current.size > MAX_RENDER_BYTES:
            raise DeletionCoverageUnprovenError(
                f"playlist exceeds the {MAX_RENDER_BYTES}-byte limit: {location.raw_path!r}"
            )
        reader = self._reader_factory(entry, transport)  # type: ignore[arg-type]
        try:
            data = await reader.read(
                location,
                FilePrecondition(size=current.size, modified_at=current.modified_at),
                max_bytes=max(current.size, 1),
            )
        except Exception as exc:
            raise DeletionStalePlanError(f"playlist could not be read exactly: {location.raw_path!r}") from exc
        finally:
            await reader.aclose()
        if len(data) != current.size:
            raise DeletionStalePlanError(f"playlist size changed while reading: {location.raw_path!r}")
        digest = hashlib.sha256(data).hexdigest()
        return (
            DeletionTarget(
                location=location,
                expected=FilePrecondition(size=current.size, modified_at=current.modified_at),
                sha256=digest,
            ),
            data,
        )

    async def supports_rewrite(self, device_id: DeviceId, location: DeviceLocation) -> bool:
        """Whether the configured publisher can replace this playlist atomically."""
        if self._publisher_factory is None:
            return False
        _entry, device, transport = self._entry_device(device_id)
        try:
            publisher = self._publisher_factory(device, transport)
            return bool(await publisher.supports(location))
        except Exception:
            return False

    async def rewrite(self, guard: PlaylistGuard) -> GuardOutcome:
        """Guarded atomic replacement followed by an independent read."""
        if guard.output is None:
            raise DeletionStalePlanError("playlist guard has no output")
        location = guard.original.location
        device_id = location.device_id
        entry, device, transport = self._entry_device(device_id)
        if self._publisher_factory is None:
            return GuardOutcome(DeletionStepState.FAILED, "deletion_coverage_unproven")
        if guard.original.expected is None or guard.original.sha256 is None:
            return GuardOutcome(DeletionStepState.FAILED, "deletion_stale_plan")
        expected = guard.original.expected
        current = (await self.observe(device_id, (location,)))[0]
        if current is None:
            return GuardOutcome(DeletionStepState.FAILED, "deletion_stale_plan", "absent")
        if not _same_facts(
            expected,
            FilePrecondition(size=current.size, modified_at=current.modified_at),
            device,
        ):
            return GuardOutcome(DeletionStepState.FAILED, "deletion_stale_plan", "original")
        if current.size > MAX_RENDER_BYTES:
            return GuardOutcome(DeletionStepState.FAILED, "deletion_coverage_unproven")
        if self._reader_factory is None:
            return GuardOutcome(DeletionStepState.FAILED, "deletion_coverage_unproven")
        reader = self._reader_factory(entry, transport)  # type: ignore[arg-type]
        try:
            original = await reader.read(location, expected, max_bytes=max(current.size, 1))
        except Exception:
            return GuardOutcome(DeletionStepState.FAILED, "deletion_stale_plan", "unknown")
        finally:
            await reader.aclose()
        if hashlib.sha256(original).hexdigest() != guard.original.sha256:
            return GuardOutcome(DeletionStepState.FAILED, "deletion_stale_plan", "original")
        request = PlaylistReplaceRequest(
            location=location,
            expected=expected,
            original_sha256=guard.original.sha256,
            output=guard.output,
            output_sha256=hashlib.sha256(guard.output).hexdigest(),
        )
        try:
            publisher = self._publisher_factory(device, transport)
            supported = await publisher.supports(location)
        except Exception:
            return GuardOutcome(DeletionStepState.FAILED, "deletion_coverage_unproven")
        if not supported:
            return GuardOutcome(DeletionStepState.FAILED, "deletion_coverage_unproven")
        try:
            await publisher.replace(request)
        except InvalidPlaylistPublishRequestError:
            return GuardOutcome(DeletionStepState.FAILED, "deletion_step_failed", "original")
        except PlaylistPublishUncertain:
            return GuardOutcome(DeletionStepState.UNCERTAIN, "deletion_step_uncertain", "unknown")
        except PlaylistPublishRejected:
            return GuardOutcome(DeletionStepState.FAILED, "deletion_step_failed", "original")
        except Exception:
            return GuardOutcome(DeletionStepState.UNCERTAIN, "deletion_step_uncertain", "unknown")
        after = (await self.observe(device_id, (location,)))[0]
        if after is None:
            return GuardOutcome(DeletionStepState.FAILED, "deletion_step_failed", "absent")
        reader = self._reader_factory(entry, transport)  # type: ignore[arg-type]
        try:
            written = await reader.read(
                location,
                FilePrecondition(size=after.size, modified_at=after.modified_at),
                max_bytes=max(after.size, 1),
            )
        except Exception:
            return GuardOutcome(DeletionStepState.UNCERTAIN, "deletion_step_uncertain", "unknown")
        finally:
            await reader.aclose()
        if written == guard.output:
            return GuardOutcome(DeletionStepState.DONE, None, "output")
        if hashlib.sha256(written).hexdigest() == guard.original.sha256:
            return GuardOutcome(DeletionStepState.FAILED, "deletion_step_failed", "original")
        return GuardOutcome(DeletionStepState.UNCERTAIN, "deletion_step_uncertain", "divergent")

    async def unlink(self, target: DeletionTarget) -> GuardOutcome:
        """Delete one exact file, or verify a sealed confirmed absence."""
        location = target.location
        _entry, device, transport = self._entry_device(location.device_id)
        current = (await self.observe(location.device_id, (location,)))[0]
        if target.expected is None:
            if current is None:
                return GuardOutcome(DeletionStepState.DONE, None, "absent")
            return GuardOutcome(DeletionStepState.FAILED, "deletion_stale_plan", "original")
        if current is None:
            return GuardOutcome(DeletionStepState.FAILED, "deletion_stale_plan", "absent")
        expected = target.expected
        if not _same_facts(
            expected,
            FilePrecondition(size=current.size, modified_at=current.modified_at),
            device,
        ):
            return GuardOutcome(DeletionStepState.FAILED, "deletion_stale_plan", "divergent")
        if target.sha256 is not None:
            from syncope.application.evidence import full_sha256

            try:
                digest = await full_sha256(
                    transport,
                    device,
                    location,
                    size=current.size,
                    modified_at=current.modified_at,
                    budget=self._hashing,
                )
            except Exception:
                return GuardOutcome(DeletionStepState.FAILED, "deletion_stale_plan", "unknown")
            if digest != target.sha256:
                return GuardOutcome(DeletionStepState.FAILED, "deletion_stale_plan", "divergent")
        try:
            await transport.remove(location, expected=expected)
        except Exception as exc:
            if _pre_dispatch_failure(exc):
                return GuardOutcome(DeletionStepState.FAILED, "deletion_step_failed", "original")
            return GuardOutcome(DeletionStepState.UNCERTAIN, "deletion_step_uncertain", "unknown")
        try:
            after = (await self.observe(location.device_id, (location,)))[0]
        except Exception:
            return GuardOutcome(DeletionStepState.UNCERTAIN, "deletion_step_uncertain", "unknown")
        if after is None:
            return GuardOutcome(DeletionStepState.DONE, None, "absent")
        return GuardOutcome(DeletionStepState.UNCERTAIN, "deletion_step_uncertain", "original")


def _pre_dispatch_failure(exc: Exception) -> bool:
    """Classify an untyped transport error as a safe pre-dispatch failure.

    Transport errors are not typed. Known pre-dispatch tokens (preconditions,
    missing targets, permission refusals) produce a safe `FAILED`; every other
    error stays `UNCERTAIN` because a partial mutation may already have
    happened and must not be retried blindly.
    """
    text = f"{type(exc).__name__} {exc}".casefold()
    return any(
        token in text
        for token in (
            "precondition",
            "notfound",
            "unsafe",
            "invalid",
            "unsupported",
            "unavailable",
            "permission",
            "readonly",
        )
    )


__all__ = [
    "DeletionGuards",
    "DeletionPublisherProtocol",
    "GuardOutcome",
    "PlaylistInventory",
]
