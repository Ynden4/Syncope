"""Android catalog reader: one full pull into a private temporary file (ADR-0027).

The pull uses the existing precondition-checked transport, then verifies the
exact local size and re-observes the remote source. Metadata and both hashes
are computed from the same local file; the file and cache reservation are
released in `finally` on success, error and cancellation.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from typing import BinaryIO, cast

from syncope.application.catalog.errors import (
    CatalogFileError,
    CatalogOversizedFileError,
    CatalogReadError,
    CatalogSourceChangedError,
)
from syncope.application.catalog.ports import CatalogFileSessionProtocol
from syncope.application.dto.catalog import (
    MAX_ANDROID_METADATA_CHUNK_BYTES,
    MIN_ANDROID_METADATA_CHUNK_BYTES,
)
from syncope.domain.catalog.models import (
    AudioFileObservation,
    CatalogDiagnostic,
    CatalogDiagnosticKind,
    HashOutcome,
    MetadataResult,
    TagMode,
)
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.devices.scan import FilePrecondition
from syncope.infra.adb.errors import (
    AdbDeviceError,
    AdbOperationCancelledError,
    AdbPreconditionError,
    AdbTransportError,
)
from syncope.infra.adb.range_reader import BlockCachedRangeFile
from syncope.infra.cache.workspace import CatalogWorkspace
from syncope.infra.hashing.service import compute_hashes, hash_file
from syncope.infra.metadata.mutagen_reader import parse_metadata


class _LocalCatalogSession:
    def __init__(
        self,
        path: Path,
        observation: AudioFileObservation,
        *,
        chunk_bytes: int,
        tag_mode: TagMode,
    ) -> None:
        self._path = path
        self._observation = observation
        self._chunk_bytes = chunk_bytes
        self._tag_mode = tag_mode

    async def metadata(self) -> MetadataResult:
        return await asyncio.to_thread(self._metadata_sync)

    def _metadata_sync(self) -> MetadataResult:
        try:
            with self._path.open("rb") as fileobj:
                return parse_metadata(
                    fileobj,
                    filename=PurePosixPath(self._observation.location.raw_path).name,
                    path=self._observation.location.raw_path,
                    tag_mode=self._tag_mode,
                )
        except OSError as exc:
            raise CatalogReadError(f"cannot read temporary file ({type(exc).__name__})") from exc

    async def hashes(self, *, fast_hash_bytes: int | None, full_hash_enabled: bool) -> HashOutcome:
        return await asyncio.to_thread(self._hash_sync, fast_hash_bytes, full_hash_enabled)

    def _hash_sync(self, fast_hash_bytes: int | None, full_hash_enabled: bool) -> HashOutcome:
        try:
            return hash_file(
                self._path,
                size=self._observation.size,
                fast_hash_bytes=fast_hash_bytes,
                full_hash_enabled=full_hash_enabled,
                chunk_bytes=self._chunk_bytes,
            )
        except OSError as exc:
            return HashOutcome(
                diagnostics=(
                    CatalogDiagnostic(
                        path=self._observation.location.raw_path,
                        kind=CatalogDiagnosticKind.HASH_ERROR,
                        message=f"cannot hash temporary file ({type(exc).__name__})",
                    ),
                )
            )


class AndroidCatalogFileReader:
    """Per-scan reader that pulls each file once into `paths.tmp`."""

    def __init__(
        self,
        device: BaseDevice,
        *,
        tmp_root: Path,
        max_cache_bytes: int,
        chunk_bytes: int = 1024 * 1024,
        tag_mode: TagMode = TagMode.NORMAL,
    ) -> None:
        if chunk_bytes <= 0:
            raise ValueError("chunk_bytes must be positive")
        self._device = device
        self._workspace = CatalogWorkspace(tmp_root, max_cache_bytes=max_cache_bytes)
        self._chunk_bytes = chunk_bytes
        self._tag_mode = tag_mode
        self._started = False
        self._closed = False

    def _ensure_started(self) -> None:
        if not self._started:
            self._workspace.start()
            self._started = True

    @asynccontextmanager
    async def open_session(
        self,
        observation: AudioFileObservation,
        *,
        max_file_bytes: int,
    ) -> AsyncIterator[CatalogFileSessionProtocol]:
        if observation.size > max_file_bytes:
            raise CatalogOversizedFileError(f"file exceeds the temporary-file limit: {observation.size} bytes")
        self._ensure_started()
        staging = self._workspace.new_staging_path(observation.location.raw_path)
        await self._workspace.reserve(observation.size)
        try:
            await self._pull(observation, staging)
            await self._verify_local(observation, staging)
            await self._verify_source(observation)
            yield _LocalCatalogSession(
                staging,
                observation,
                chunk_bytes=self._chunk_bytes,
                tag_mode=self._tag_mode,
            )
        finally:
            self._workspace.discard(staging)
            await self._workspace.release(observation.size)

    async def _pull(self, observation: AudioFileObservation, staging: Path) -> None:
        try:
            await self._device.pull(
                observation.location,
                staging,
                expected=FilePrecondition(size=observation.size, modified_at=observation.modified_at),
            )
        except (AdbTransportError, AdbOperationCancelledError):
            raise
        except AdbPreconditionError as exc:
            raise CatalogSourceChangedError(str(exc)) from exc
        except AdbDeviceError as exc:
            raise CatalogFileError(str(exc)) from exc

    async def _verify_local(self, observation: AudioFileObservation, staging: Path) -> None:
        try:
            actual = staging.stat().st_size
        except OSError as exc:
            raise CatalogReadError(f"cannot stat temporary file ({type(exc).__name__})") from exc
        if actual != observation.size:
            raise CatalogSourceChangedError(f"temporary file size changed: {actual} != {observation.size}")

    async def _verify_source(self, observation: AudioFileObservation) -> None:
        try:
            result = await self._device.take_snapshot_for([observation.location])
        except (AdbTransportError, AdbOperationCancelledError):
            raise
        except AdbDeviceError as exc:
            raise CatalogFileError(str(exc)) from exc
        if result.issues:
            raise CatalogFileError("cannot re-observe the source file")
        if len(result.snapshot.entries) != 1:
            raise CatalogSourceChangedError("source file disappeared during the pull")
        entry = result.snapshot.entries[0]
        if entry.size != observation.size or entry.modified_at != observation.modified_at:
            raise CatalogSourceChangedError("source file changed during the pull")

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await asyncio.to_thread(self._workspace.close)


class _SliceCatalogSession:
    """Metadata and fast hash over the same block-cached range file."""

    def __init__(
        self,
        device: BaseDevice,
        observation: AudioFileObservation,
        *,
        tag_mode: TagMode,
        max_bytes: int,
        chunk_bytes: int,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self._observation = observation
        self._tag_mode = tag_mode
        self._chunk_bytes = chunk_bytes
        self._range = BlockCachedRangeFile(
            device,
            observation.location,
            size=observation.size,
            block_bytes=chunk_bytes,
            max_bytes=max_bytes,
            loop=loop,
        )

    async def metadata(self) -> MetadataResult:
        return await asyncio.to_thread(self._metadata_sync)

    def _metadata_sync(self) -> MetadataResult:
        stream: BinaryIO = cast(BinaryIO, self._range)
        try:
            result = parse_metadata(
                stream,
                filename=PurePosixPath(self._observation.location.raw_path).name,
                path=self._observation.location.raw_path,
                tag_mode=self._tag_mode,
            )
        except CatalogFileError:
            raise
        except OSError as exc:
            raise CatalogReadError(f"cannot read Android metadata ({type(exc).__name__})") from exc
        # mutagen wraps arbitrary file-object failures into a parse error; the
        # explicit range failure must still become the documented per-file one.
        error = self._range.error
        if error is not None:
            raise error
        return result

    async def hashes(self, *, fast_hash_bytes: int | None, full_hash_enabled: bool) -> HashOutcome:
        return await asyncio.to_thread(self._hash_sync, fast_hash_bytes, full_hash_enabled)

    def _hash_sync(self, fast_hash_bytes: int | None, full_hash_enabled: bool) -> HashOutcome:
        diagnostics: list[CatalogDiagnostic] = []
        if full_hash_enabled:
            diagnostics.append(
                CatalogDiagnostic(
                    path=self._observation.location.raw_path,
                    kind=CatalogDiagnosticKind.FULL_HASH_SKIPPED,
                    message="full hash is skipped in partial Android metadata mode",
                )
            )
        stream: BinaryIO = cast(BinaryIO, self._range)
        try:
            self._range.seek(0)
            outcome = compute_hashes(
                stream,
                size=self._observation.size,
                fast_hash_bytes=fast_hash_bytes,
                full_hash_enabled=False,
                chunk_bytes=self._chunk_bytes,
            )
        except CatalogFileError:
            raise
        except OSError as exc:
            diagnostics.append(
                CatalogDiagnostic(
                    path=self._observation.location.raw_path,
                    kind=CatalogDiagnosticKind.HASH_ERROR,
                    message=f"cannot hash Android range ({type(exc).__name__})",
                )
            )
            return HashOutcome(diagnostics=tuple(diagnostics))
        return HashOutcome(fast=outcome.fast, diagnostics=tuple(diagnostics))

    def close(self) -> None:
        self._range.close()


class AndroidSliceCatalogFileReader:
    """Per-scan Android reader that never pulls the file (ADR-0028).

    Metadata is parsed through block-cached range reads and the fast hash reads
    only its configured prefix from the same source. `max_file_bytes` and the
    temporary-file cache budget are intentionally ignored; the metadata budget
    is the only read bound.
    """

    def __init__(
        self,
        device: BaseDevice,
        *,
        max_bytes: int,
        chunk_bytes: int,
        tag_mode: TagMode = TagMode.NORMAL,
    ) -> None:
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer")
        if (
            type(chunk_bytes) is not int
            or not MIN_ANDROID_METADATA_CHUNK_BYTES <= chunk_bytes <= MAX_ANDROID_METADATA_CHUNK_BYTES
        ):
            raise ValueError("chunk_bytes must be between 64 KiB and 256 KiB")
        if chunk_bytes > max_bytes:
            raise ValueError("chunk_bytes must not exceed max_bytes")
        self._device = device
        self._max_bytes = max_bytes
        self._chunk_bytes = chunk_bytes
        self._tag_mode = tag_mode

    @asynccontextmanager
    async def open_session(
        self,
        observation: AudioFileObservation,
        *,
        max_file_bytes: int,
    ) -> AsyncIterator[CatalogFileSessionProtocol]:
        del max_file_bytes
        loop = asyncio.get_running_loop()
        await self._verify_source(observation)
        session = _SliceCatalogSession(
            self._device,
            observation,
            tag_mode=self._tag_mode,
            max_bytes=self._max_bytes,
            chunk_bytes=self._chunk_bytes,
            loop=loop,
        )
        try:
            yield session
        except BaseException:
            raise
        else:
            await self._verify_source(observation)
        finally:
            session.close()

    async def _verify_source(self, observation: AudioFileObservation) -> None:
        try:
            result = await self._device.take_snapshot_for([observation.location])
        except (AdbTransportError, AdbOperationCancelledError):
            raise
        except AdbDeviceError as exc:
            raise CatalogFileError(str(exc)) from exc
        if result.issues:
            raise CatalogFileError("cannot re-observe the source file")
        if len(result.snapshot.entries) != 1:
            raise CatalogSourceChangedError("source file disappeared during the partial read")
        entry = result.snapshot.entries[0]
        if entry.size != observation.size or entry.modified_at != observation.modified_at:
            raise CatalogSourceChangedError("source file changed during the partial read")

    async def aclose(self) -> None:
        return None


__all__ = ["AndroidCatalogFileReader", "AndroidSliceCatalogFileReader"]
