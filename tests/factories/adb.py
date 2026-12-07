"""Typed in-memory ADB gateway used by Android transport tests."""

from __future__ import annotations

import asyncio
import re
import shlex
import stat
from collections.abc import AsyncIterable, AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from syncope.infra.adb._client import DirectoryListing, RemoteDirEntry, RemoteStat, ShellResult
from syncope.infra.adb._time import epoch_to_datetime
from syncope.infra.adb.errors import AdbAlreadyExistsError, AdbDeviceError, AdbIOError


@dataclass
class FakeNode:
    """One in-memory Android object."""

    mode: int
    data: bytes = b""
    mtime: int = 0
    size_override: int | None = None
    dev: int = 7
    ino: int = 0
    children: dict[str, FakeNode] = field(default_factory=dict)

    @property
    def stat(self) -> RemoteStat:
        size = (
            self.size_override if self.size_override is not None else (len(self.data) if stat.S_ISREG(self.mode) else 0)
        )
        return RemoteStat(mode=self.mode, size=size, mtime=self.mtime, dev=self.dev, ino=self.ino)

    @property
    def is_dir(self) -> bool:
        return stat.S_ISDIR(self.mode)


class FakeGateway:
    """A small in-memory implementation of the narrow gateway protocol."""

    def __init__(self, *, serial: str = "SERIAL") -> None:
        self.serial = serial
        self.roots: dict[str, str] = {}
        self.nodes: dict[str, FakeNode] = {}
        self.connections = 0
        self.features_value = frozenset({"stat_v2", "ls_v2", "shell_v2"})
        self.shell_calls: list[str] = []
        self.fail_transport = False
        self.recv_hook: Callable[[], None] | None = None
        self.fail_listing: set[str] = set()
        self.listing_errors: dict[str, AdbDeviceError] = {}
        self.stat_errors: dict[str, AdbDeviceError] = {}
        self.stat_hook: Callable[[str], None] | None = None
        self.hardlink_supported = True
        self.rename_supported = True
        self.gnu_rename_supported = True
        self.toybox_rename_supported = True
        self.rename_uncertain = False
        self.rename_cancelled = False
        self.stage_rename_uncertain = False
        self.stage_rename_cancelled = False
        self.before_rename_hook: Callable[[], None] | None = None
        self.exclusive_failure_code: int | None = None
        self.publish_failure_code: int | None = None
        self.publish_replace_hook: Callable[[str], None] | None = None
        self.touch_noop = False
        self._next_ino = 1
        self.nodes["/"] = FakeNode(stat.S_IFDIR | 0o755, ino=self._ino())

    # -- tree building -------------------------------------------------
    def add_root(self, configured: str, physical: str) -> None:
        self.roots[configured] = physical
        self.mkdirs(physical)

    def mkdirs(self, path: str) -> None:
        """Create a directory chain for test fixtures."""
        current = PurePosixPath("/")
        for part in PurePosixPath(path).parts[1:]:
            current = current / part
            if self.nodes.get(str(current)) is None:
                self.mkdir(str(current))

    def node(self, path: str) -> FakeNode | None:
        return self.nodes.get(str(PurePosixPath(path)))

    def mkdir(self, path: str, *, mtime: int = 0) -> FakeNode:
        pure = PurePosixPath(path)
        parent = self.nodes.get(str(pure.parent))
        if parent is None and str(pure) != "/":
            raise KeyError(f"parent missing: {pure.parent}")
        node = FakeNode(stat.S_IFDIR | 0o755, mtime=mtime, ino=self._ino())
        self.nodes[str(pure)] = node
        if parent is not None:
            parent.children[pure.name] = node
        return node

    def put_file(
        self,
        path: str,
        data: bytes,
        *,
        mtime: int = 0,
        mode: int = 0o644,
        ino: int | None = None,
    ) -> FakeNode:
        pure = PurePosixPath(path)
        parent = self.nodes.get(str(pure.parent))
        if parent is None:
            raise KeyError(f"parent missing: {pure.parent}")
        node = FakeNode(stat.S_IFREG | mode, data=data, mtime=mtime, ino=ino or self._ino())
        self.nodes[str(pure)] = node
        parent.children[pure.name] = node
        return node

    def put_symlink(self, path: str) -> FakeNode:
        pure = PurePosixPath(path)
        parent = self.nodes.get(str(pure.parent))
        if parent is None:
            raise KeyError(f"parent missing: {pure.parent}")
        node = FakeNode(stat.S_IFLNK | 0o777, ino=self._ino())
        self.nodes[str(pure)] = node
        parent.children[pure.name] = node
        return node

    def _ino(self) -> int:
        value = self._next_ino
        self._next_ino += 1
        return value

    def _physical(self, path: str) -> str:
        for configured, physical in sorted(self.roots.items(), key=lambda item: len(item[0]), reverse=True):
            if path == configured or path.startswith(configured + "/"):
                return physical + path[len(configured) :]
        return path

    def _assigned_paths(self, command: str) -> list[str]:
        pattern = r"p=('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|[^;]+)"
        return [shlex.split(match.strip())[0] for match in re.findall(pattern, command)]

    # -- gateway protocol ---------------------------------------------
    async def features(self) -> frozenset[str]:
        if self.fail_transport:
            raise AdbIOError("transport failed")
        return self.features_value

    async def stat(self, path: str) -> RemoteStat | None:
        if self.stat_hook is not None:
            self.stat_hook(str(PurePosixPath(path)))
        error = self.stat_errors.get(str(PurePosixPath(path)))
        if error is not None:
            raise error
        node = self.node(path)
        return None if node is None else node.stat

    async def listdir(self, path: str) -> DirectoryListing | None:
        if str(PurePosixPath(path)) in self.fail_listing:
            from syncope.infra.adb.errors import AdbAccessError

            raise AdbAccessError(f"access denied: {path}")
        node = self.node(path)
        if node is None or not node.is_dir:
            return None
        entries: list[RemoteDirEntry] = []
        for name, child in sorted(node.children.items()):
            entries.append(RemoteDirEntry(name=name, stat=child.stat))
        return DirectoryListing(
            entries=tuple(entries),
            complete=False,
            reason="test listing completeness is unconfirmed",
            error=self.listing_errors.get(str(PurePosixPath(path))),
        )

    async def recv(self, path: str) -> AsyncIterator[bytes]:
        node = self.node(path)
        if node is None or not stat.S_ISREG(node.mode):
            raise AdbIOError(f"not a file: {path}")
        for index in range(0, len(node.data), 3):
            if self.recv_hook is not None:
                self.recv_hook()
            yield node.data[index : index + 3]

    async def send(self, path: str, chunks: AsyncIterable[bytes], *, mode: int, mtime: int) -> None:
        if self.node(path) is not None:
            raise AdbAlreadyExistsError(path)
        data = b"".join([chunk async for chunk in chunks])
        pure = PurePosixPath(path)
        parent = self.node(str(pure.parent))
        if parent is None:
            raise AdbIOError(f"parent missing: {pure.parent}")
        node = FakeNode(stat.S_IFREG | mode, data=data, mtime=mtime, ino=self._ino())
        self.nodes[str(pure)] = node
        parent.children[pure.name] = node

    async def shell(
        self,
        command: str,
        *,
        timeout: float | None = None,
        expect_status: bool = True,
    ) -> ShellResult:
        self.shell_calls.append(command)
        if self.fail_transport:
            raise AdbIOError("transport failed")
        if command.startswith("missing="):
            return ShellResult(b"", 0)
        if command.startswith("readlink -f "):
            raw = command[len("readlink -f ") :]
            configured = shlex.split(raw)[0]
            physical = self.roots.get(configured)
            if physical is None:
                for mapped, physical_root in sorted(self.roots.items(), key=lambda item: len(item[0]), reverse=True):
                    if configured.startswith(mapped + "/"):
                        physical = physical_root + configured[len(mapped) :]
                        break
            if physical is None and self.node(configured) is not None:
                physical = configured
            if physical is None or self.node(physical) is None:
                return ShellResult(b"", 1)
            return ShellResult(physical.encode() + b"\n", 0)
        if command.startswith("i=0; p=") and "printf 'S" in command:
            paths = self._assigned_paths(command)
            lines = []
            for index, path in enumerate(paths):
                node = self.node(path)
                if node is None:
                    lines.append(f"S{index}\t2\t")
                else:
                    lines.append(f"S{index}\t0\t{self._stat_text(node.stat)}")
            return ShellResult(("\n".join(lines)).encode(), 0)
        if command.startswith("i=0; p=") and "printf 'M" in command:
            paths = self._assigned_paths(command)
            lines = []
            for index, path in enumerate(paths):
                if self.node(path) is None:
                    pure = PurePosixPath(path)
                    self.mkdir(path)
                    lines.append(f"M{index}\t1")
                else:
                    lines.append(f"M{index}\t0")
            return ShellResult(("\n".join(lines)).encode(), 0)
        if command.startswith("stat -c "):
            parsed = shlex.split(command)
            path = parsed[-2] if parsed and parsed[-1].startswith("2>") else parsed[-1]
            node = self.node(path)
            if node is None:
                return ShellResult(b"", 1)
            return ShellResult(self._stat_text(node.stat).encode(), 0)
        if command.startswith("if [ -e ") or command.startswith("if [ -L "):
            path = shlex.split(command)[2]
            return ShellResult(b"", 0 if self.node(path) is not None else 1)
        if command.startswith("touch -d @"):
            seconds = int(command.split("@", 1)[1].split()[0])
            parsed = shlex.split(command)
            path = parsed[-2] if parsed and parsed[-1].startswith("2>") else parsed[-1]
            node = self.node(path)
            if node is None:
                return ShellResult(b"", 1)
            node.mtime = seconds
            return ShellResult(b"", 0)
        if command.startswith("dd if="):
            return self._dd(command)
        if command.startswith("mv "):
            parsed = shlex.split(command)
            no_copy = parsed[:4] == ["mv", "--no-copy", "-fT", "--"] and len(parsed) == 6
            toybox = parsed[:3] == ["mv", "-fT", "--"] and len(parsed) == 5
            if no_copy:
                if not self.rename_supported or not self.gnu_rename_supported:
                    return ShellResult(b"mv: unrecognized option --no-copy", 1)
                source, target = parsed[4], parsed[5]
            elif toybox:
                if not self.rename_supported or not self.toybox_rename_supported:
                    return ShellResult(b"mv: move refused", 1)
                source, target = parsed[3], parsed[4]
            else:
                return ShellResult(b"unsupported mv syntax", 1)
            node = self.node(source)
            if node is None or not stat.S_ISREG(node.mode):
                return ShellResult(b"No such file", 1)
            if self.before_rename_hook is not None and ".syncope-playlist-stage-" in source:
                self.before_rename_hook()
            existing = self.node(target)
            if existing is not None and (existing.is_dir or not stat.S_ISREG(existing.mode)):
                return ShellResult(b"cannot replace a non-regular target", 1)
            pure = PurePosixPath(target)
            parent = self.node(str(pure.parent))
            if parent is None:
                return ShellResult(b"No such file", 1)
            self._detach(source)
            replaced = FakeNode(
                stat.S_IFREG | stat.S_IMODE(node.mode),
                data=node.data,
                mtime=node.mtime,
                ino=node.ino,
            )
            self.nodes[str(pure)] = replaced
            parent.children[pure.name] = replaced
            if self.rename_cancelled:
                raise asyncio.CancelledError
            if self.stage_rename_cancelled and ".syncope-playlist-stage-" in source:
                raise asyncio.CancelledError
            if self.rename_uncertain:
                return ShellResult(b"", 1)
            if self.stage_rename_uncertain and ".syncope-playlist-stage-" in source:
                return ShellResult(b"", 1)
            return ShellResult(b"", 0)
        if command.startswith("mkdir "):
            path = shlex.split(command)[1]
            if self.node(path) is not None:
                return ShellResult(b"", 1)
            self.mkdir(path)
            return ShellResult(b"", 0)
        if command.startswith("rmdir "):
            path = shlex.split(command)[1]
            node = self.node(path)
            if node is None or node.children:
                return ShellResult(b"", 1)
            self._detach(path)
            return ShellResult(b"", 0)
        if command.startswith("rm "):
            path = shlex.split(command)[1]
            node = self.node(path)
            if node is None:
                return ShellResult(b"", 1)
            self._detach(path)
            return ShellResult(b"", 0)
        if command.startswith("ln -s "):
            source, target = shlex.split(command)[2:4]
            if self.node(target) is not None:
                return ShellResult(b"File exists", 1)
            pure = PurePosixPath(target)
            parent = self.node(str(pure.parent))
            if parent is None:
                return ShellResult(b"No such file", 1)
            linked = FakeNode(stat.S_IFLNK | 0o777, data=source.encode(), ino=self._ino())
            self.nodes[str(pure)] = linked
            parent.children[pure.name] = linked
            return ShellResult(b"", 0)
        if command.startswith("ln "):
            if not self.hardlink_supported:
                return ShellResult(b"Operation not supported", 1)
            parts = shlex.split(command)
            if len(parts) > 3 and parts[1] == "-T":
                source, target = parts[2], parts[3]
            else:
                source, target = parts[1], parts[2]
            if self.node(target) is not None:
                return ShellResult(b"File exists", 1)
            node = self.node(source)
            if node is None:
                return ShellResult(b"No such file", 1)
            pure = PurePosixPath(target)
            parent = self.node(str(pure.parent))
            if parent is None:
                return ShellResult(b"No such file", 1)
            linked = FakeNode(node.mode, data=node.data, mtime=node.mtime, dev=node.dev, ino=node.ino)
            self.nodes[str(pure)] = linked
            parent.children[pure.name] = linked
            return ShellResult(b"", 0)
        if command.startswith("p=") and "SYNCOPE_REMOVE" in command:
            return self._remove_checked(command)
        if "exec 3> " in command and "SYNCOPE_PUBLISH:OPENED" in command:
            return self._exclusive_publish_fd(command)
        if command.startswith("if ( set -C; : >"):
            return self._exclusive_publish(command)
        if command.startswith("( set -C; if exec 3>"):
            return self._exclusive_publish(command)
        if command.startswith("if ( set -C; exec 3>"):
            return self._exclusive_publish(command)
        if command.startswith("( set -C; : > "):
            parsed = shlex.split(command)
            path = parsed[parsed.index(">") + 1]
            if self.node(path) is not None:
                return ShellResult(b"", 1)
            pure = PurePosixPath(path)
            parent = self.node(str(pure.parent))
            if parent is None:
                return ShellResult(b"", 1)
            self.put_file(path, b"")
            return ShellResult(b"", 0)
        if command.startswith("if ( set -C; exec 3> "):
            return self._exclusive_publish(command)
        raise AssertionError(f"unexpected fake shell command: {command}")

    def _stat_text(self, value: RemoteStat) -> str:
        return f"{value.dev} {value.ino} {value.mode:x} {value.size} {value.mtime}"

    def _detach(self, path: str) -> None:
        pure = PurePosixPath(path)
        self.nodes.pop(str(pure), None)
        parent = self.node(str(pure.parent))
        if parent is not None:
            parent.children.pop(pure.name, None)

    def _dd(self, command: str) -> ShellResult:
        parsed = shlex.split(command)
        path = next(item[3:] for item in parsed if item.startswith("if="))
        skip = int(next(item.split("=", 1)[1] for item in parsed if item.startswith("skip=")))
        count = int(next(item.split("=", 1)[1] for item in parsed if item.startswith("count=")))
        bytewise = "iflag=skip_bytes,count_bytes" in parsed or "bs=1" in parsed
        if not bytewise:
            return ShellResult(b"", 1)
        node = self.node(path)
        if node is None:
            return ShellResult(b"", 1)
        return ShellResult(node.data[skip : skip + count], 0)

    def _remove_checked(self, command: str) -> ShellResult:
        paths = self._assigned_paths(command)
        path = paths[0]
        node = self.node(path)
        if node is None:
            return ShellResult(b"SYNCOPE_REMOVE:2", 0)
        if not stat.S_ISREG(node.mode):
            return ShellResult(b"SYNCOPE_REMOVE:4", 0)
        expected_dev = re.search(r'\[ "\$1" = "(\d+)" \]', command)
        expected_ino = re.search(r'\[ "\$2" = "(\d+)" \]', command)
        expected_size = re.search(r'\[ "\$4" = "(\d+)" \]', command)
        expected_mtime = re.search(r'\[ "\$5" = "(\d+)" \]', command)
        if (
            (expected_dev is not None and node.dev != int(expected_dev.group(1)))
            or (expected_ino is not None and node.ino != int(expected_ino.group(1)))
            or (expected_size is not None and node.stat.size != int(expected_size.group(1)))
            or (expected_mtime is not None and node.mtime != int(expected_mtime.group(1)))
        ):
            return ShellResult(b"SYNCOPE_REMOVE:3", 0)
        self._detach(path)
        return ShellResult(b"SYNCOPE_REMOVE:0", 0)

    def _exclusive_publish_fd(self, command: str) -> ShellResult:
        """Emulate the single-descriptor exclusive publication procedure."""
        target = shlex.split(command.split("exec 3> ", 1)[1].split(" ||", 1)[0])[0]
        in_probe = any(part.startswith(".syncope-probe-") for part in PurePosixPath(target).parts)
        failure = self.exclusive_failure_code if in_probe else self.publish_failure_code
        if failure == 6:
            return ShellResult(b"", 1)
        if self.node(target) is not None:
            return ShellResult(b"", 1)
        staging = shlex.split(command.split("cat ", 1)[1].split(" >&3", 1)[0])[0]
        node = self.node(staging)
        if node is None:
            return ShellResult(b"SYNCOPE_PUBLISH:OPENED\n", 2)
        size = int(re.search(r'\[ "\$4" = "(\d+)" \]', command).group(1))
        mtime = int(re.search(r'\[ "\$5" = "(\d+)" \]', command).group(1))
        target_mtime = node.mtime if self.touch_noop else mtime
        created = self.put_file(target, node.data, mtime=target_mtime)
        original_ino = created.ino
        if not in_probe and self.publish_replace_hook is not None:
            self.publish_replace_hook(target)
            created = self.node(target)
        if failure == 2:
            return ShellResult(b"SYNCOPE_PUBLISH:OPENED\n", 2)
        if failure == 3:
            return ShellResult(b"SYNCOPE_PUBLISH:OPENED\n", 3)
        if (
            failure == 4
            or created is None
            or created.ino != original_ino
            or created.stat.size != size
            or created.stat.mtime != mtime
        ):
            return ShellResult(b"SYNCOPE_PUBLISH:OPENED\n", 4)
        return ShellResult(b"SYNCOPE_PUBLISH:OPENED\nSYNCOPE_PUBLISH:0\n", 0)

    def _exclusive_publish(self, command: str) -> ShellResult:
        if ": > " in command:
            target = shlex.split(command.split(": > ", 1)[1].split(";", 1)[0])[0]
        else:
            target = shlex.split(command.split("exec 3> ", 1)[1].split(" )", 1)[0])[0].rstrip(";")
        if "SYNCOPE_PUBLISH" not in command:
            staging = shlex.split(command.split("cat ", 1)[1].split(" >&3", 1)[0])[0]
            node = self.node(staging)
            if node is None:
                return ShellResult(b"", 1)
            if self.node(target) is not None:
                return ShellResult(b"", 1)
            self.put_file(target, node.data)
            return ShellResult(b"", 0)
        if self.exclusive_failure_code is not None:
            return ShellResult(f"SYNCOPE_PUBLISH:{self.exclusive_failure_code}".encode(), 0)
        staging = shlex.split(command.split("cat ", 1)[1].split(" >&3", 1)[0])[0]
        mtime = int(command.split('"$5" = "', 1)[1].split('"', 1)[0])
        node = self.node(staging)
        if node is None:
            return ShellResult(b"SYNCOPE_PUBLISH:2", 0)
        if self.node(target) is not None:
            return ShellResult(b"SYNCOPE_PUBLISH:1", 0)
        self.put_file(target, node.data, mtime=mtime)
        return ShellResult(b"SYNCOPE_PUBLISH:0", 0)

    async def close(self) -> None:
        return None

    @property
    def now(self) -> int:
        """Expose the helper's epoch convention for tests."""
        return 1_700_000_000

    def mtime(self, seconds: int) -> object:
        return epoch_to_datetime(seconds)
