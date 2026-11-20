"""Block-cached range file over `BaseDevice.read_slice` (ADR-0028).

The file-like object is consumed synchronously by mutagen from a worker thread
while the actual transport calls run on the owning event loop. Every fetched
block counts against one shared metadata budget, and a one-block lookahead
prefetch keeps sequential container parsing cheap without reading the file.
"""

from __future__ import annotations

import asyncio
import contextlib
import os

from syncope.application.catalog.errors import (
    CatalogFileError,
    CatalogPartialReadLimitError,
    CatalogPartialReadUnsupportedError,
    CatalogReadError,
)
from syncope.domain.devices.ports import BaseDevice
from syncope.domain.paths.models import DeviceLocation
from syncope.infra.adb.errors import (
    AdbDeviceError,
    AdbOperationCancelledError,
    AdbTransportError,
    AdbUnsupportedCapabilityError,
)


class BlockCachedRangeFile:
    """Seekable read-only file-like object backed by bounded remote slices."""

    def __init__(
        self,
        device: BaseDevice,
        location: DeviceLocation,
        *,
        size: int,
        block_bytes: int,
        max_bytes: int,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        if type(size) is not int or size < 0:
            raise ValueError("range size must be a non-negative integer")
        if type(block_bytes) is not int or block_bytes <= 0:
            raise ValueError("block_bytes must be a positive integer")
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer")
        self._device = device
        self._location = location
        self._size = size
        self._block_bytes = block_bytes
        self._max_bytes = max_bytes
        self._loop = loop
        self._blocks: dict[int, bytes] = {}
        self._fetched = 0
        self._position = 0
        self._closed = False
        self._error: Exception | None = None
        self.name = location.raw_path

    @property
    def closed(self) -> bool:
        """Whether the file-like object was closed."""
        return self._closed

    @property
    def fetched_bytes(self) -> int:
        """Total bytes fetched from the device so far."""
        return self._fetched

    @property
    def error(self) -> Exception | None:
        """Last explicit read failure; mutagen may hide it behind a parse error."""
        return self._error

    def readable(self) -> bool:
        """The range file is always readable."""
        return True

    def seekable(self) -> bool:
        """The range file supports random access."""
        return True

    def tell(self) -> int:
        """Current logical position."""
        return self._position

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        """Move the logical position; no transport read happens here."""
        if whence == os.SEEK_SET:
            position = offset
        elif whence == os.SEEK_CUR:
            position = self._position + offset
        elif whence == os.SEEK_END:
            position = self._size + offset
        else:
            raise ValueError(f"invalid whence: {whence}")
        if position < 0:
            raise ValueError("negative seek position")
        self._position = position
        return position

    def read(self, size: int = -1) -> bytes:
        """Read up to `size` bytes, fetching only the missing blocks."""
        if self._closed:
            raise ValueError("I/O operation on closed range file")
        if size is None or size < 0:
            size = self._size - self._position
        if size == 0 or self._position >= self._size:
            return b""
        end = min(self._position + size, self._size)
        first = self._position // self._block_bytes
        last = (end - 1) // self._block_bytes
        parts: list[bytes] = []
        for index in range(first, last + 1):
            block = self._block(index)
            start = index * self._block_bytes
            begin = max(self._position - start, 0)
            finish = min(end - start, len(block))
            if finish > begin:
                parts.append(block[begin:finish])
        data = b"".join(parts)
        self._position += len(data)
        return data

    def readinto(self, buffer: bytearray | memoryview) -> int:
        """Fill a writable buffer from the current position."""
        data = self.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)

    def close(self) -> None:
        """Drop the cache; the underlying transport stays open."""
        self._closed = True
        self._blocks.clear()

    def _block(self, index: int) -> bytes:
        cached = self._blocks.get(index)
        if cached is not None:
            return cached
        block = self._fetch(index)
        self._blocks[index] = block
        next_index = index + 1
        if next_index * self._block_bytes < self._size and next_index not in self._blocks:
            with contextlib.suppress(CatalogFileError):
                self._blocks[next_index] = self._fetch(next_index, record=False)
        return block

    def _fetch(self, index: int, *, record: bool = True) -> bytes:
        try:
            return self._fetch_block(index)
        except Exception as exc:
            if record:
                self._error = exc
            raise

    def _fetch_block(self, index: int) -> bytes:
        offset = index * self._block_bytes
        if offset >= self._size:
            return b""
        wanted = min(self._block_bytes, self._size - offset)
        if self._fetched + wanted > self._max_bytes:
            raise CatalogPartialReadLimitError(
                f"partial metadata read exceeded {self._max_bytes} bytes for {self._location.raw_path}"
            )
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._device.read_slice(self._location, offset, wanted),
                self._loop,
            )
            data = future.result()
        except AdbUnsupportedCapabilityError as exc:
            raise CatalogPartialReadUnsupportedError(str(exc)) from exc
        except (AdbTransportError, AdbOperationCancelledError):
            raise
        except AdbDeviceError as exc:
            raise CatalogReadError(f"cannot read Android metadata range ({type(exc).__name__})") from exc
        except RuntimeError as exc:
            raise CatalogReadError(f"cannot schedule an Android metadata range read ({type(exc).__name__})") from exc
        if not isinstance(data, (bytes, bytearray)) or len(data) != wanted:
            actual = len(data) if isinstance(data, (bytes, bytearray)) else type(data).__name__
            raise CatalogReadError(f"short Android metadata range: {actual} != {wanted}")
        payload = bytes(data)
        self._fetched += len(payload)
        return payload


__all__ = ["BlockCachedRangeFile"]
