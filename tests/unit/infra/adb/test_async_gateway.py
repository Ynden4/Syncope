"""Protocol-level tests for the narrow async ADB gateway."""

from __future__ import annotations

import asyncio
import contextlib
import struct

import pytest

from syncope.infra.adb._client import AsyncAdbGateway, RemoteStat
from syncope.infra.adb.errors import (
    AdbAccessError,
    AdbDeviceOfflineError,
    AdbDeviceUnauthorizedError,
    AdbProtocolError,
    AdbTimeoutError,
    AdbTransportUnavailableError,
    AdbUnsupportedCapabilityError,
)


class FakeAdbServer:
    """Minimal ADB server implementing the frames used by the gateway."""

    def __init__(self, *, features: bytes = b"stat_v2,ls_v2,shell_v2") -> None:
        self.features = features
        self.stats: dict[str, tuple[int, int, int]] = {}
        self.listings: dict[str, list[str]] = {}
        self.files: dict[str, bytes] = {}
        self.shell_output = b""
        self.fail_stats: dict[str, str] = {}
        self.fail_listings: dict[str, str] = {}
        self.dnt_error: int | None = None
        self.malformed_stat = False
        self.transport_fail: str | None = None
        self.delay = 0.0
        self.active = 0
        self.max_active = 0
        self.connections = 0
        self.writes: dict[str, bytes] = {}
        self.sync_commands: list[bytes] = []
        self._server: asyncio.AbstractServer | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(BaseException):
                await task
        if self._server is not None:
            await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        self.active += 1
        self.connections += 1
        self.max_active = max(self.max_active, self.active)
        try:
            while True:
                header = await reader.readexactly(4)
                length = int(header, 16)
                command = (await reader.readexactly(length)).decode("utf-8", "replace")
                if await self._dispatch(command, reader, writer):
                    continue
                return
        except (asyncio.IncompleteReadError, ConnectionError):
            return
        finally:
            self.active -= 1
            writer.close()
            with contextlib.suppress(BaseException):
                await writer.wait_closed()
            if task is not None:
                self._tasks.discard(task)

    async def _dispatch(self, command: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bool:
        if command.startswith("host-serial:") and command.endswith(":features"):
            writer.write(b"OKAY" + f"{len(self.features):04x}".encode() + self.features)
            await writer.drain()
            return True
        if command.startswith("host:transport:"):
            if self.transport_fail is not None:
                message = self.transport_fail.encode()
                writer.write(b"FAIL" + f"{len(message):04x}".encode() + message)
                await writer.drain()
                return False
            writer.write(b"OKAY")
            await writer.drain()
            return True
        if command == "sync:":
            writer.write(b"OKAY")
            await writer.drain()
            await self._sync(reader, writer)
            return False
        if command.startswith("shell:"):
            writer.write(b"OKAY")
            await writer.drain()
            if self.delay:
                await asyncio.sleep(self.delay)
            writer.write(self.shell_output)
            await writer.drain()
            return False
        writer.write(b"FAIL" + f"{4:04x}".encode() + b"nope")
        await writer.drain()
        return False

    async def _sync(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        command = await reader.readexactly(4)
        self.sync_commands.append(command)
        length = struct.unpack("<I", await reader.readexactly(4))[0]
        path = (await reader.readexactly(length)).decode("utf-8", "surrogateescape")
        if command in (b"STAT", b"STA2", b"LST2"):
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.malformed_stat:
                writer.write(b"STAT\x00")
                await writer.drain()
                return
            if path in self.fail_stats:
                message = self.fail_stats[path].encode()
                writer.write(b"FAIL" + struct.pack("<I", len(message)) + message)
                await writer.drain()
                return
            if command == b"STAT":
                mode, size, mtime = self.stats.get(path, (0, 0, 0))
                if path not in self.stats:
                    message = b"No such file or directory"
                    writer.write(b"FAIL" + struct.pack("<I", len(message)) + message)
                else:
                    writer.write(b"STAT" + struct.pack("<III", mode, size, mtime))
                await writer.drain()
                return
            error = 0 if path in self.stats else 2
            mode, size, mtime = self.stats.get(path, (0, 0, 0))
            payload = struct.pack("<IQQIIIIQqqq", error, 9, 10, mode, 1, 0, 0, size, 0, mtime, mtime)
            writer.write(command + payload)
            await writer.drain()
            return
        if command in (b"LIST", b"LIS2"):
            if path in self.fail_listings:
                message = self.fail_listings[path].encode()
                writer.write(b"FAIL" + struct.pack("<I", len(message)) + message)
                await writer.drain()
                return
            if path not in self.listings:
                message = b"No such file or directory"
                writer.write(b"FAIL" + struct.pack("<I", len(message)) + message)
                await writer.drain()
                return
            for index, name in enumerate(self.listings[path]):
                encoded = name.encode("utf-8")
                if command == b"LIS2":
                    error = self.dnt_error if index == 0 and self.dnt_error is not None else 0
                    payload = struct.pack("<IQQIIIIQqqqI", error, 9, 10, 0o100644, 1, 0, 0, 3, 0, 7, 7, len(encoded))
                    writer.write(b"DNT2" + payload + encoded)
                else:
                    writer.write(b"DENT" + struct.pack("<IIII", 0o100644, 3, 7, len(encoded)) + encoded)
            writer.write(b"DONE")
            await writer.drain()
            return
        if command == b"RECV":
            if path not in self.files:
                message = b"No such file or directory"
                writer.write(b"FAIL" + struct.pack("<I", len(message)) + message)
                await writer.drain()
                return
            data = self.files[path]
            for index in range(0, len(data), 3):
                chunk = data[index : index + 3]
                writer.write(b"DATA" + struct.pack("<I", len(chunk)) + chunk)
            writer.write(b"DONE")
            await writer.drain()
            return
        if command == b"SEND":
            target, _, mode = path.rpartition(",")
            del mode
            chunks = bytearray()
            while True:
                tag = await reader.readexactly(4)
                if tag == b"DATA":
                    size = struct.unpack("<I", await reader.readexactly(4))[0]
                    chunks.extend(await reader.readexactly(size))
                elif tag == b"DONE":
                    await reader.readexactly(4)
                    break
                else:
                    raise AssertionError(f"unexpected send frame: {tag!r}")
            self.writes[target] = bytes(chunks)
            writer.write(b"OKAY")
            await writer.drain()
            return
        raise AssertionError(f"unexpected sync command: {command!r}")


async def _with_server(scenario: object) -> None:
    server = FakeAdbServer()
    port = await server.start()
    try:
        await scenario(server, port)  # type: ignore[operator]
    finally:
        await server.stop()


def test_features_stat_list_recv_and_send() -> None:
    async def scenario(server: FakeAdbServer, port: int) -> None:
        server.stats["/a"] = (0o100644, 5, 123)
        server.listings["/"] = ["a", "b"]
        server.files["/a"] = b"hello"
        gateway = AsyncAdbGateway("SERIAL", port=port, read_timeout=1)
        try:
            assert "stat_v2" in await gateway.features()
            assert await gateway.stat("/a") == RemoteStat(0o100644, 5, 123, 9, 10)
            assert await gateway.stat("/missing") is None
            listing = await gateway.listdir("/")
            assert listing is not None
            assert listing.complete is False
            assert listing.reason is not None
            assert [entry.name for entry in listing.entries] == ["a", "b"]
            assert b"".join([chunk async for chunk in gateway.recv("/a")]) == b"hello"

            async def chunks():
                yield b"abc"
                yield b"def"

            await gateway.send("/new", chunks(), mode=0o644, mtime=42)
            assert server.writes["/new"] == b"abcdef"
            assert b"LST2" in server.sync_commands
            assert b"LIS2" in server.sync_commands
        finally:
            await gateway.close()

    asyncio.run(_with_server(scenario))  # type: ignore[arg-type]


def test_fail_and_malformed_frames_are_typed() -> None:
    async def scenario(server: FakeAdbServer, port: int) -> None:
        server.fail_stats["/private"] = "Permission denied"
        gateway = AsyncAdbGateway("SERIAL", port=port, read_timeout=1)
        try:
            with pytest.raises(AdbAccessError):
                await gateway.stat("/private")
            server.malformed_stat = True
            server.stats["/broken"] = (0o100644, 1, 1)
            with pytest.raises(AdbProtocolError):
                await gateway.stat("/broken")
        finally:
            await gateway.close()

    asyncio.run(_with_server(scenario))  # type: ignore[arg-type]


def test_connection_limit_and_socket_cleanup_on_cancel() -> None:
    async def scenario(server: FakeAdbServer, port: int) -> None:
        server.stats["/a"] = (0o100644, 1, 1)
        server.delay = 0.05
        gateway = AsyncAdbGateway("SERIAL", port=port, read_timeout=1, max_connections=1)
        try:
            await asyncio.gather(gateway.stat("/a"), gateway.stat("/a"), gateway.stat("/a"))
            assert server.max_active == 1

            server.delay = 10
            task = asyncio.create_task(gateway.stat("/a"))
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.05)
            assert server.active <= 1
        finally:
            await gateway.close()

    asyncio.run(_with_server(scenario))  # type: ignore[arg-type]


def test_timeout_and_refused_server_never_start_a_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    import async_adbutils._adb as adb_module

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("the ADB CLI must never be started by the transport")

    monkeypatch.setattr(adb_module, "async_run", forbidden)

    async def scenario(server: FakeAdbServer, port: int) -> None:
        server.delay = 10
        gateway = AsyncAdbGateway("SERIAL", port=port, connect_timeout=1, read_timeout=0.05)
        try:
            with pytest.raises(AdbTimeoutError):
                await gateway.stat("/a")
        finally:
            await gateway.close()

        refused = AsyncAdbGateway("SERIAL", port=_unused_port(), connect_timeout=0.2)
        try:
            with pytest.raises((AdbTransportUnavailableError, AdbTimeoutError)):
                await refused.features()
        finally:
            await refused.close()

    asyncio.run(_with_server(scenario))  # type: ignore[arg-type]


def _unused_port() -> int:
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def test_offline_and_unauthorized_transports_are_typed() -> None:
    async def scenario(server: FakeAdbServer, port: int) -> None:
        gateway = AsyncAdbGateway("SERIAL", port=port, read_timeout=1)
        try:
            server.transport_fail = "device offline"
            with pytest.raises(AdbDeviceOfflineError):
                await gateway.stat("/a")
            server.transport_fail = "unauthorized"
            with pytest.raises(AdbDeviceUnauthorizedError):
                await gateway.stat("/a")
        finally:
            await gateway.close()

    asyncio.run(_with_server(scenario))  # type: ignore[arg-type]


def test_listing_requires_the_ls_v2_profile() -> None:
    async def scenario(server: FakeAdbServer, port: int) -> None:
        server.features = b"stat_v2,shell_v2"
        gateway = AsyncAdbGateway("SERIAL", port=port, read_timeout=1)
        try:
            with pytest.raises(AdbUnsupportedCapabilityError):
                await gateway.listdir("/")
        finally:
            await gateway.close()

    asyncio.run(_with_server(scenario))  # type: ignore[arg-type]


def test_partial_listing_with_entry_error_keeps_entries_and_is_not_complete() -> None:
    async def scenario(server: FakeAdbServer, port: int) -> None:
        server.listings["/"] = ["a", "b"]
        server.dnt_error = 13
        gateway = AsyncAdbGateway("SERIAL", port=port, read_timeout=1)
        try:
            listing = await gateway.listdir("/")
            assert listing is not None
            assert listing.complete is False
            assert isinstance(listing.error, AdbAccessError)
            assert [entry.name for entry in listing.entries] == ["b"]
        finally:
            await gateway.close()

    asyncio.run(_with_server(scenario))  # type: ignore[arg-type]


def test_missing_and_empty_listings_are_distinct_and_empty_is_not_complete() -> None:
    async def scenario(server: FakeAdbServer, port: int) -> None:
        server.listings["/"] = []
        gateway = AsyncAdbGateway("SERIAL", port=port, read_timeout=1)
        try:
            assert await gateway.listdir("/missing") is None
            listing = await gateway.listdir("/")
            assert listing is not None
            assert listing.entries == ()
            assert listing.complete is False
        finally:
            await gateway.close()

    asyncio.run(_with_server(scenario))  # type: ignore[arg-type]


def test_listing_eacces_is_an_access_error_not_absence() -> None:
    async def scenario(server: FakeAdbServer, port: int) -> None:
        server.fail_listings["/private"] = "Permission denied"
        gateway = AsyncAdbGateway("SERIAL", port=port, read_timeout=1)
        try:
            with pytest.raises(AdbAccessError):
                await gateway.listdir("/private")
        finally:
            await gateway.close()

    asyncio.run(_with_server(scenario))  # type: ignore[arg-type]


def test_shell_status_is_separate_from_payload() -> None:
    async def scenario(server: FakeAdbServer, port: int) -> None:
        server.shell_output = b"payload\x1eSYNCOPE_STATUS:7"
        gateway = AsyncAdbGateway("SERIAL", port=port, read_timeout=1)
        try:
            result = await gateway.shell("do something")
            assert result.output == b"payload"
            assert result.status == 7
            server.shell_output = b"\x00\x01binary"
            binary = await gateway.shell("cat", expect_status=False)
            assert binary.output == b"\x00\x01binary"
        finally:
            await gateway.close()

    asyncio.run(_with_server(scenario))  # type: ignore[arg-type]


def test_bounded_shell_reads_until_eof_and_rejects_partial_results() -> None:
    async def scenario(server: FakeAdbServer, port: int) -> None:
        server.shell_output = b"a\x00b\x1eSYNCOPE_STATUS:0"
        gateway = AsyncAdbGateway("SERIAL", port=port, read_timeout=1)
        try:
            result = await gateway.shell_bounded("find", timeout=1, max_bytes=1024)
            assert result.output == b"a\x00b"
            assert result.status == 0

            server.shell_output = b"x" * 4096 + b"\x1eSYNCOPE_STATUS:0"
            with pytest.raises(AdbProtocolError):
                await gateway.shell_bounded("find", timeout=1, max_bytes=128)

            server.shell_output = b"no status"
            with pytest.raises(AdbProtocolError):
                await gateway.shell_bounded("find", timeout=1, max_bytes=1024)

            server.shell_output = b"payload\x1eSYNCOPE_STATUS:oops"
            with pytest.raises(AdbProtocolError):
                await gateway.shell_bounded("find", timeout=1, max_bytes=1024)
        finally:
            await gateway.close()

    asyncio.run(_with_server(scenario))  # type: ignore[arg-type]
