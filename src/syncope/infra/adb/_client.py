"""Thin typed gateway over ADB protocol primitives.

The library supplies an asyncio ADB connection and framing helpers. This module
deliberately does not use its high-level ``Sync``/``AdbDevice`` APIs: those
overwrite files, use current time on push, use local naive datetimes and start
the adb CLI as a side effect. Each gateway call owns one socket and closes it in
``finally``; a semaphore bounds the number of concurrent sessions.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import stat
import struct
from collections.abc import AsyncIterable, AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, cast

from async_adbutils import AdbConnection
from async_adbutils.errors import AdbError, AdbTimeout

from syncope.infra.adb._time import epoch_to_datetime
from syncope.infra.adb.errors import (
    AdbAccessError,
    AdbAlreadyExistsError,
    AdbConfigurationError,
    AdbDeviceError,
    AdbDeviceOfflineError,
    AdbDeviceUnauthorizedError,
    AdbIOError,
    AdbNotADirectoryError,
    AdbNotAFileError,
    AdbNotFoundError,
    AdbProtocolError,
    AdbTimeoutError,
    AdbTransportError,
    AdbTransportUnavailableError,
    AdbUnsupportedCapabilityError,
)

_SYNC_DATA_MAX = 64 * 1024
_FAIL_MISSING = ("no such file", "not found", "does not exist")
_STATUS_MARKER = b"\x1eSYNCOPE_STATUS:"
_V2_STAT = "stat_v2"
_V2_LIST = "ls_v2"
MAX_SYNC_PATH = 1024
_MAX_EPOCH_SECONDS = 253_402_300_799
_V2_STAT_STRUCT = struct.Struct("<IQQIIIIQqqq")
_V2_DENT_STRUCT = struct.Struct("<IQQIIIIQqqqI")


@dataclass(frozen=True, slots=True)
class RemoteStat:
    """Numeric facts observed on Android without naive datetime conversion."""

    mode: int
    size: int
    mtime: int
    dev: int | None = None
    ino: int | None = None

    @property
    def modified_at(self) -> datetime:
        """Whole-second aware UTC timestamp."""
        if not 0 <= self.mtime <= _MAX_EPOCH_SECONDS:
            raise AdbProtocolError(f"remote timestamp is outside the supported range: {self.mtime}")
        return epoch_to_datetime(self.mtime)

    @property
    def is_regular(self) -> bool:
        """Whether the object is a regular file."""
        return stat.S_ISREG(self.mode)

    @property
    def is_directory(self) -> bool:
        """Whether the object is a directory."""
        return stat.S_ISDIR(self.mode)

    @property
    def is_symlink(self) -> bool:
        """Whether the object is a symbolic link."""
        return stat.S_ISLNK(self.mode)


@dataclass(frozen=True, slots=True)
class RemoteDirEntry:
    """One directory entry with numeric facts read from the sync stream."""

    name: str
    stat: RemoteStat


@dataclass(frozen=True, slots=True)
class DirectoryListing:
    """Directory entries plus an explicit coverage statement.

    ``DONE`` terminates the sync response but does not prove that ``opendir``
    and every ``readdir`` call succeeded. A listing is therefore never promoted
    to complete by the transport alone.
    """

    entries: tuple[RemoteDirEntry, ...]
    complete: bool = False
    reason: str | None = None
    error: AdbDeviceError | None = None


@dataclass(frozen=True, slots=True)
class ShellResult:
    """Raw shell bytes and a separately verified exit status."""

    output: bytes
    status: int | None


class AdbGateway(Protocol):
    """Narrow transport protocol used by the Android device adapter."""

    async def features(self) -> frozenset[str]:
        """Device feature flags reported by the ADB server."""

    async def stat(self, path: str) -> RemoteStat | None:
        """Observe one path; ``None`` means confirmed absence."""

    async def listdir(self, path: str) -> DirectoryListing | None:
        """List a directory; ``None`` means confirmed absence."""

    def recv(self, path: str) -> AsyncIterator[bytes]:
        """Stream regular-file contents."""

    async def send(self, path: str, chunks: AsyncIterable[bytes], *, mode: int, mtime: int) -> None:
        """Stream bytes to a remote path with an explicit timestamp."""

    async def shell_bounded(
        self,
        command: str,
        *,
        timeout: float,
        max_bytes: int,
    ) -> ShellResult:
        """Run one bounded shell command and parse its exit status."""

    async def shell(
        self,
        command: str,
        *,
        timeout: float | None = None,
        expect_status: bool = True,
    ) -> ShellResult:
        """Run one shell command and optionally parse its exit status."""

    async def close(self) -> None:
        """Release resources held by the gateway."""


class _NoSpawnConnection(AdbConnection):  # type: ignore[misc]
    """ADB connection that never launches the adb CLI as a fallback."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        connect_timeout: float,
        read_timeout: float,
    ) -> None:
        """Store the endpoint and timeouts without starting any process."""
        super().__init__(host, port)
        self._syncope_host = host
        self._syncope_port = port
        self._connect_timeout = connect_timeout
        self.timeout = read_timeout

    async def _safe_connect(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        try:
            async with asyncio.timeout(self._connect_timeout):
                return await asyncio.open_connection(self._syncope_host, self._syncope_port, limit=1 << 20)
        except TimeoutError as error:
            raise AdbTimeoutError("timed out connecting to the ADB server") from error
        except OSError as error:
            raise AdbTransportUnavailableError(f"cannot connect to the ADB server: {error}") from error


def _encode_path(path: str) -> bytes:
    """Encode a configured path into ADB sync bytes."""
    encoded = path.encode("utf-8", "surrogateescape")
    if not encoded or len(encoded) > MAX_SYNC_PATH:
        raise AdbConfigurationError(f"ADB sync path must contain 1..{MAX_SYNC_PATH} bytes: {path!r}")
    return encoded


def _remote_failure(message: str, path: str) -> AdbDeviceError:
    """Translate a sync ``FAIL`` message into a typed Android error."""
    lowered = message.casefold()
    if any(marker in lowered for marker in _FAIL_MISSING):
        return AdbNotFoundError(f"path does not exist: {path}")
    if "permission denied" in lowered or "operation not permitted" in lowered:
        return AdbAccessError(f"access denied: {path}")
    if "is a directory" in lowered:
        return AdbNotAFileError(f"not a regular file: {path}")
    if "not a directory" in lowered:
        return AdbNotADirectoryError(f"not a directory: {path}")
    if "file exists" in lowered or "already exists" in lowered:
        return AdbAlreadyExistsError(f"target already exists: {path}")
    return AdbIOError(f"remote operation failed for {path}: {message}")


def _transport_failure(message: str) -> AdbDeviceError:
    """Translate an ADB handshake failure into a typed transport error."""
    lowered = message.casefold()
    if "unauthorized" in lowered or "authentication" in lowered:
        return AdbDeviceUnauthorizedError("device is not authorized for ADB")
    if "offline" in lowered:
        return AdbDeviceOfflineError("device is offline")
    if "no devices" in lowered or "not found" in lowered or "cannot connect" in lowered:
        return AdbTransportUnavailableError(message)
    return AdbTransportError(message)


def _errno_failure(error: int, path: str) -> AdbDeviceError:
    """Translate a sync-v2 errno into a typed Android error."""
    if error == errno.ENOENT:
        return AdbNotFoundError(f"path does not exist: {path}")
    if error in (errno.EACCES, errno.EPERM):
        return AdbAccessError(f"access denied: {path}")
    if error == errno.ENOTDIR:
        return AdbNotADirectoryError(f"not a directory: {path}")
    if error == errno.EISDIR:
        return AdbNotAFileError(f"not a regular file: {path}")
    if error == errno.EEXIST:
        return AdbAlreadyExistsError(f"target already exists: {path}")
    return AdbIOError(f"remote operation failed for {path}: errno {error}")


class AsyncAdbGateway:
    """Concrete narrow gateway built on asyncio ADB connections."""

    def __init__(
        self,
        serial: str,
        *,
        host: str = "127.0.0.1",
        port: int = 5037,
        connect_timeout: float = 10.0,
        read_timeout: float = 60.0,
        write_timeout: float = 60.0,
        max_connections: int = 4,
    ) -> None:
        """Configure the gateway without opening a socket.

        Args:
            serial: ADB transport serial or wireless transport identifier.
            host: ADB server host.
            port: ADB server port.
            connect_timeout: Socket connect timeout in seconds.
            read_timeout: Per-frame read timeout in seconds.
            write_timeout: Per-frame write timeout in seconds.
            max_connections: Maximum number of concurrent sessions.

        Raises:
            AdbConfigurationError: A configuration value is invalid.

        """
        if not serial or not serial.strip():
            raise AdbConfigurationError("ADB serial must not be empty")
        if not host or not host.strip():
            raise AdbConfigurationError("ADB host must not be empty")
        if type(port) is not int or not 1 <= port <= 65535:
            raise AdbConfigurationError("ADB port must be an integer in 1..65535")
        for name, value in (
            ("connect_timeout", connect_timeout),
            ("read_timeout", read_timeout),
            ("write_timeout", write_timeout),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise AdbConfigurationError(f"{name} must be positive")
        if type(max_connections) is not int or max_connections < 1:
            raise AdbConfigurationError("max_connections must be a positive integer")
        self._serial = serial
        self._host = host
        self._port = port
        self._connect_timeout = float(connect_timeout)
        self._read_timeout = float(read_timeout)
        self._write_timeout = float(write_timeout)
        self._semaphore = asyncio.Semaphore(max_connections)
        self._features: frozenset[str] | None = None
        self._features_lock = asyncio.Lock()
        self._closed = False

    async def _connect(self) -> _NoSpawnConnection:
        """Open one connection with a bounded connect time."""
        connection = _NoSpawnConnection(
            self._host,
            self._port,
            connect_timeout=self._connect_timeout,
            read_timeout=self._read_timeout,
        )
        try:
            await connection.safe_connect()
        except BaseException:
            await self._close_quietly(connection)
            raise
        return connection

    @staticmethod
    async def _close_quietly(connection: AdbConnection) -> None:
        """Close a connection without masking the primary failure."""
        with contextlib.suppress(BaseException):
            await connection.close()

    async def _send_bytes(self, connection: AdbConnection, data: bytes) -> None:
        """Write one frame with a bounded write timeout."""
        try:
            async with asyncio.timeout(self._write_timeout):
                await connection.send(data)
        except TimeoutError as error:
            raise AdbTimeoutError("timed out writing to the ADB server") from error
        except OSError as error:
            raise AdbTransportError(f"ADB write failed: {error}") from error

    async def _read_exact(self, connection: AdbConnection, size: int) -> bytes:
        """Read an exact frame or raise a typed timeout/protocol error."""
        try:
            data = await connection.read(size)
        except AdbTimeout as error:
            raise AdbTimeoutError("timed out reading from the ADB server") from error
        except asyncio.IncompleteReadError as error:
            raise AdbProtocolError("ADB server closed the stream early") from error
        except OSError as error:
            raise AdbTransportError(f"ADB read failed: {error}") from error
        if len(data) != size:
            raise AdbProtocolError(f"short ADB frame: {len(data)} != {size}")
        return cast(bytes, data)

    async def _check_okay(self, connection: AdbConnection) -> None:
        """Consume an OKAY/FAIL response and translate transport failures."""
        tag = await self._read_exact(connection, 4)
        if tag == b"OKAY":
            return
        if tag == b"FAIL":
            message = await self._read_string_block(connection)
            raise _transport_failure(message)
        raise AdbProtocolError(f"unexpected ADB response: {tag!r}")

    async def _read_string_block(self, connection: AdbConnection) -> str:
        """Read a length-prefixed host string block."""
        raw_length = await self._read_exact(connection, 4)
        try:
            size = int(raw_length, 16)
        except ValueError as error:
            raise AdbProtocolError(f"malformed ADB string length: {raw_length!r}") from error
        if size < 0 or size > 16 * 1024 * 1024:
            raise AdbProtocolError("ADB string block is too large")
        return (await self._read_exact(connection, size)).decode("utf-8", "replace")

    async def _send_command(self, connection: AdbConnection, command: str) -> None:
        """Send one length-prefixed ADB service command."""
        encoded = command.encode("utf-8")
        if len(encoded) > 0xFFFF:
            raise AdbConfigurationError(f"ADB service command is too long: {len(encoded)} bytes")
        await self._send_bytes(connection, f"{len(encoded):04x}".encode("ascii") + encoded)
        await self._check_okay(connection)

    @contextlib.asynccontextmanager
    async def _session(self, service: str) -> AsyncIterator[AdbConnection]:
        """Own one transport connection for the duration of a service call."""
        if self._closed:
            raise AdbConfigurationError("ADB gateway is closed")
        async with self._semaphore:
            connection = await self._connect()
            try:
                try:
                    await self._send_command(connection, f"host:transport:{self._serial}")
                    await self._send_command(connection, service)
                except AdbDeviceError:
                    raise
                except AdbError as error:
                    raise _transport_failure(str(error)) from error
                yield connection
            finally:
                await self._close_quietly(connection)

    async def _host_command(self, command: str) -> str:
        """Run a host-level command that does not use a device transport."""
        if self._closed:
            raise AdbConfigurationError("ADB gateway is closed")
        async with self._semaphore:
            connection = await self._connect()
            try:
                try:
                    await self._send_command(connection, command)
                except AdbDeviceError:
                    raise
                except AdbError as error:
                    raise _transport_failure(str(error)) from error
                return await self._read_string_block(connection)
            finally:
                await self._close_quietly(connection)

    async def features(self) -> frozenset[str]:
        """Read and cache device feature flags."""
        if self._features is not None:
            return self._features
        async with self._features_lock:
            if self._features is None:
                text = await self._host_command(f"host-serial:{self._serial}:features")
                self._features = frozenset(part.strip() for part in text.split(",") if part.strip())
            return self._features

    async def _uses_v2_stat(self) -> bool:
        """Whether the device advertises 64-bit sync stat support."""
        return _V2_STAT in await self.features()

    async def _uses_v2_list(self) -> bool:
        """Whether the device advertises 64-bit sync directory listings."""
        return _V2_LIST in await self.features()

    @staticmethod
    def _sync_request(command: bytes, path: str) -> bytes:
        """Build one sync request frame with a binary path."""
        encoded = _encode_path(path)
        return command + struct.pack("<I", len(encoded)) + encoded

    async def _read_fail(self, connection: AdbConnection) -> str:
        """Read a length-prefixed sync ``FAIL`` message."""
        size_data = await self._read_exact(connection, 4)
        size = struct.unpack("<I", size_data)[0]
        if size > 1024 * 1024:
            raise AdbProtocolError("sync FAIL message is too large")
        return (await self._read_exact(connection, size)).decode("utf-8", "replace")

    async def stat(self, path: str) -> RemoteStat | None:
        """Observe one path with mandatory 64-bit numeric facts."""
        if not await self._uses_v2_stat():
            raise AdbUnsupportedCapabilityError("device lacks 64-bit sync stat support (stat_v2)")
        async with self._session("sync:") as connection:
            await self._send_bytes(connection, self._sync_request(b"LST2", path))
            tag = await self._read_exact(connection, 4)
            if tag == b"FAIL":
                message = await self._read_fail(connection)
                if any(marker in message.casefold() for marker in _FAIL_MISSING):
                    return None
                raise _remote_failure(message, path)
            if tag not in (b"LST2", b"STA2"):
                raise AdbProtocolError(f"unexpected sync stat response: {tag!r}")
            error, dev, ino, mode, _nlink, _uid, _gid, size, _atime, mtime, _ctime = _V2_STAT_STRUCT.unpack(
                await self._read_exact(connection, _V2_STAT_STRUCT.size)
            )
            if error == errno.ENOENT:
                return None
            if error:
                raise _errno_failure(error, path)
            return RemoteStat(mode=mode, size=size, mtime=mtime, dev=dev, ino=ino)

    async def listdir(self, path: str) -> DirectoryListing | None:
        """List one directory using the 64-bit sync listing profile.

        The response is explicitly marked incomplete: a ``DONE`` frame proves
        only that the daemon finished writing, not that ``opendir`` and every
        ``readdir`` succeeded. Entry-level errors are preserved as partial
        results instead of discarding the entries that were observed.
        """
        if not await self._uses_v2_list():
            raise AdbUnsupportedCapabilityError("device lacks 64-bit sync directory listing support (ls_v2)")
        async with self._session("sync:") as connection:
            await self._send_bytes(connection, self._sync_request(b"LIS2", path))
            entries: list[RemoteDirEntry] = []
            first_error: AdbDeviceError | None = None
            while True:
                tag = await self._read_exact(connection, 4)
                if tag == b"DONE":
                    return DirectoryListing(
                        entries=tuple(sorted(entries, key=lambda entry: entry.name)),
                        complete=False,
                        reason=(
                            "sync directory listing ended with DONE, which does not confirm "
                            "a successful opendir/readdir"
                        ),
                        error=first_error,
                    )
                if tag == b"FAIL":
                    message = await self._read_fail(connection)
                    if any(marker in message.casefold() for marker in _FAIL_MISSING):
                        return None
                    raise _remote_failure(message, path)
                if tag != b"DNT2":
                    raise AdbProtocolError(f"unexpected sync list response: {tag!r}")
                (
                    error,
                    dev,
                    ino,
                    mode,
                    _nlink,
                    _uid,
                    _gid,
                    size,
                    _atime,
                    mtime,
                    _ctime,
                    name_length,
                ) = _V2_DENT_STRUCT.unpack(await self._read_exact(connection, _V2_DENT_STRUCT.size))
                if name_length > 4096:
                    raise AdbProtocolError("sync directory entry name is too long")
                name = (await self._read_exact(connection, name_length)).decode("utf-8", "surrogateescape")
                if error:
                    if first_error is None:
                        first_error = _errno_failure(error, path)
                    continue
                if name in (".", ".."):
                    continue
                if "/" in name or "\x00" in name:
                    raise AdbProtocolError("sync directory entry contains an invalid name")
                entries.append(
                    RemoteDirEntry(
                        name=name,
                        stat=RemoteStat(mode=mode, size=size, mtime=mtime, dev=dev, ino=ino),
                    )
                )

    async def recv(self, path: str) -> AsyncIterator[bytes]:
        """Stream a remote regular file over one sync connection."""
        async with self._session("sync:") as connection:
            await self._send_bytes(connection, self._sync_request(b"RECV", path))
            while True:
                tag = await self._read_exact(connection, 4)
                if tag == b"DONE":
                    return
                if tag == b"FAIL":
                    message = await self._read_fail(connection)
                    raise _remote_failure(message, path)
                if tag != b"DATA":
                    raise AdbProtocolError(f"unexpected sync DATA response: {tag!r}")
                size = struct.unpack("<I", await self._read_exact(connection, 4))[0]
                if size > _SYNC_DATA_MAX:
                    raise AdbProtocolError(f"sync chunk is too large: {size}")
                yield await self._read_exact(connection, size)

    async def send(self, path: str, chunks: AsyncIterable[bytes], *, mode: int, mtime: int) -> None:
        """Stream bytes to a remote path and require an explicit DONE acknowledgement."""
        if type(mode) is not int or mode < 0:
            raise AdbConfigurationError("remote file mode must be a non-negative integer")
        if type(mtime) is not int or not 0 <= mtime <= 0xFFFFFFFF:
            raise AdbConfigurationError("remote mtime must fit an unsigned 32-bit integer")
        encoded = _encode_path(path)
        spec = encoded + b"," + str(mode).encode("ascii")
        if len(spec) > MAX_SYNC_PATH:
            raise AdbConfigurationError(f"ADB SEND path specification is limited to {MAX_SYNC_PATH} bytes")
        async with self._session("sync:") as connection:
            await self._send_bytes(connection, b"SEND" + struct.pack("<I", len(spec)) + spec)
            async for chunk in chunks:
                if not chunk:
                    continue
                if len(chunk) > _SYNC_DATA_MAX:
                    raise AdbConfigurationError(f"sync chunk exceeds {_SYNC_DATA_MAX} bytes")
                await self._send_bytes(connection, b"DATA" + struct.pack("<I", len(chunk)) + chunk)
            await self._send_bytes(connection, b"DONE" + struct.pack("<I", mtime))
            tag = await self._read_exact(connection, 4)
            if tag == b"OKAY":
                return
            if tag == b"FAIL":
                message = await self._read_fail(connection)
                raise _remote_failure(message, path)
            raise AdbProtocolError(f"unexpected sync SEND acknowledgement: {tag!r}")

    async def shell_bounded(
        self,
        command: str,
        *,
        timeout: float,
        max_bytes: int,
    ) -> ShellResult:
        """Run a shell command and read its output with strict bounds.

        The same status postfix as :meth:`shell` is used. Output is read in
        bounded chunks until EOF; overflow, a missing status marker or a
        malformed status is a protocol error. A partial result is never
        returned as evidence.
        """
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise AdbConfigurationError("bounded shell timeout must be positive")
        if type(max_bytes) is not int or max_bytes <= 0:
            raise AdbConfigurationError("bounded shell byte limit must be a positive integer")
        script = f"{command}; printf '\\036SYNCOPE_STATUS:%s' \"$?\""
        async with self._session("shell:" + script) as connection:
            connection.settimeout(float(timeout))
            chunks: list[bytes] = []
            total = 0
            try:
                async with asyncio.timeout(timeout):
                    while True:
                        try:
                            chunk = await connection.read(64 * 1024)
                        except asyncio.IncompleteReadError as error:
                            chunk = error.partial
                            if chunk:
                                total += len(chunk)
                                if total > max_bytes:
                                    raise AdbProtocolError("bounded shell output exceeds its byte limit") from error
                                chunks.append(chunk)
                            break
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise AdbProtocolError("bounded shell output exceeds its byte limit")
                        chunks.append(chunk)
            except TimeoutError as error:
                raise AdbTimeoutError("bounded shell command exceeded its time budget") from error
            except AdbTimeout as error:
                raise AdbTimeoutError("timed out reading bounded shell output") from error
            except OSError as error:
                raise AdbTransportError(f"ADB bounded shell read failed: {error}") from error
        raw = b"".join(chunks)
        index = raw.rfind(_STATUS_MARKER)
        if index < 0:
            raise AdbProtocolError("bounded shell command did not return an exit status")
        status_text = raw[index + len(_STATUS_MARKER) :]
        try:
            status = int(status_text)
        except ValueError as error:
            raise AdbProtocolError(f"malformed bounded shell exit status: {status_text!r}") from error
        return ShellResult(output=raw[:index], status=status)

    async def shell(
        self,
        command: str,
        *,
        timeout: float | None = None,
        expect_status: bool = True,
    ) -> ShellResult:
        """Run a shell command with a separately parsed exit status."""
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0):
            raise AdbConfigurationError("shell timeout must be positive")
        script = command
        if expect_status:
            script = f"{command}; printf '\\036SYNCOPE_STATUS:%s' \"$?\""
        async with self._session("shell:" + script) as connection:
            if timeout is not None:
                connection.settimeout(float(timeout))
            try:
                output = await connection.read_until_close(encoding=None)
            except AdbTimeout as error:
                raise AdbTimeoutError("timed out reading shell output") from error
            except OSError as error:
                raise AdbTransportError(f"ADB shell read failed: {error}") from error
        raw = output if isinstance(output, bytes) else cast(bytes, output)
        if not expect_status:
            return ShellResult(output=raw, status=None)
        index = raw.rfind(_STATUS_MARKER)
        if index < 0:
            raise AdbProtocolError("shell command did not return an exit status")
        status_text = raw[index + len(_STATUS_MARKER) :]
        try:
            status = int(status_text)
        except ValueError as error:
            raise AdbProtocolError(f"malformed shell exit status: {status_text!r}") from error
        return ShellResult(output=raw[:index], status=status)

    async def close(self) -> None:
        """Mark the gateway closed; sessions own and close their sockets."""
        self._closed = True
