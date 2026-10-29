"""POSIX shell building blocks for the Android transport.

Every path is passed through ``shlex.quote``; commands that produce binary data
never mix diagnostics or exit markers into the payload. Numeric ``stat`` output
is parsed instead of human-readable listing text.
"""

from __future__ import annotations

import shlex
import stat as stat_module
from collections.abc import Sequence
from dataclasses import dataclass

from syncope.infra.adb._client import AdbGateway, RemoteStat, ShellResult
from syncope.infra.adb.errors import AdbAccessError, AdbIOError, AdbNotFoundError, AdbProtocolError

STAT_FORMAT = "%d %i %f %s %Y"


def quote(path: str) -> str:
    """Quote one path or argument for the Android shell."""
    return shlex.quote(path)


def _decode_bytes(data: bytes) -> str:
    """Decode shell output without losing undecodable path bytes."""
    return data.decode("utf-8", "surrogateescape")


def _decode(result: ShellResult) -> str:
    """Decode a shell result payload."""
    return _decode_bytes(result.output)


def _require(result: ShellResult, operation: str) -> str:
    """Return decoded output or raise when the shell command failed."""
    if result.status != 0:
        detail = _decode(result).strip()
        raise AdbIOError(f"{operation} failed" + (f": {detail}" if detail else ""))
    return _decode(result)


def parse_stat_fields(text: str) -> RemoteStat:
    """Parse ``%d %i %f %s %Y`` output."""
    fields = text.split()
    if len(fields) != 5:
        raise AdbProtocolError(f"malformed stat output: {text!r}")
    try:
        device = int(fields[0])
        inode = int(fields[1])
        mode = int(fields[2], 16)
        size = int(fields[3])
        mtime = int(fields[4])
    except ValueError as error:
        raise AdbProtocolError(f"non-numeric stat output: {text!r}") from error
    return RemoteStat(mode=mode, size=size, mtime=mtime, dev=device, ino=inode)


def regular_mode(mode: int) -> bool:
    """Whether a raw mode describes a regular file."""
    return stat_module.S_ISREG(mode)


def directory_mode(mode: int) -> bool:
    """Whether a raw mode describes a directory."""
    return stat_module.S_ISDIR(mode)


def symlink_mode(mode: int) -> bool:
    """Whether a raw mode describes a symbolic link."""
    return stat_module.S_ISLNK(mode)


@dataclass(frozen=True, slots=True)
class ChainEntry:
    """One inspected prefix of a configured path."""

    path: str
    stat: RemoteStat | None


async def resolve_root(gateway: AdbGateway, raw: str) -> str | None:
    """Resolve a configured root alias to its physical path."""
    shell = gateway.shell
    result: ShellResult = await shell(f"readlink -f {quote(raw)}")
    if result.status != 0:
        return None
    physical = _decode(result).strip()
    return physical or None


_MAX_SCRIPT_CHARS = 20_000


def _path_batches(paths: Sequence[str]) -> tuple[tuple[str, ...], ...]:
    """Split path inspections so one shell service request stays bounded."""
    batches: list[tuple[str, ...]] = []
    current: list[str] = []
    size = 0
    for path in paths:
        cost = len(path.encode("utf-8", "surrogateescape")) * 3 + 400
        if current and size + cost > _MAX_SCRIPT_CHARS:
            batches.append(tuple(current))
            current = []
            size = 0
        current.append(path)
        size += cost
    if current:
        batches.append(tuple(current))
    return tuple(batches)


async def _stat_batch(gateway: AdbGateway, paths: Sequence[str]) -> tuple[ChainEntry, ...]:
    """Inspect one bounded batch of path prefixes."""
    shell = gateway.shell
    statements = ["i=0"]
    for path in paths:
        statements.append(f"p={quote(path)}")
        statements.append("unset out")
        statements.append(
            f"if out=$(stat -c '{STAT_FORMAT}' \"$p\" 2>/dev/null); then rc=0; "
            f'elif [ -e "$p" ] || [ -L "$p" ]; then '
            f"if out=$(stat -c '{STAT_FORMAT}' \"$p\" 2>/dev/null); then rc=0; else rc=13; fi; "
            "else rc=2; fi"
        )
        statements.append('printf \'S%s\\t%s\\t%s\\n\' "$i" "$rc" "$out"')
        statements.append("i=$((i+1))")
    result: ShellResult = await shell("; ".join(statements))
    if result.status != 0:
        raise AdbIOError(f"path inspection failed: {_decode(result).strip()}")
    entries: list[ChainEntry] = []
    for line in _decode(result).splitlines():
        if not line.startswith("S"):
            continue
        parts = line.split("\t", 2)
        if len(parts) != 3:
            raise AdbProtocolError(f"malformed path inspection line: {line!r}")
        try:
            index = int(parts[0][1:])
            code = int(parts[1])
        except ValueError as error:
            raise AdbProtocolError(f"malformed path inspection line: {line!r}") from error
        if index < 0 or index >= len(paths):
            raise AdbProtocolError("path inspection returned an unknown index")
        path = paths[index]
        if code == 2:
            entries.append(ChainEntry(path, None))
        elif code == 13:
            raise AdbAccessError(f"access denied: {path}")
        elif code == 0:
            entries.append(ChainEntry(path, parse_stat_fields(parts[2])))
        else:
            raise AdbIOError(f"stat failed for {path} with status {code}")
    if len(entries) != len(paths):
        raise AdbProtocolError("path inspection returned an incomplete result")
    return tuple(entries)


async def stat_chain(gateway: AdbGateway, paths: Sequence[str]) -> tuple[ChainEntry, ...]:
    """Observe every prefix and distinguish missing from inaccessible objects."""
    if not paths:
        return ()
    entries: list[ChainEntry] = []
    for batch in _path_batches(paths):
        entries.extend(await _stat_batch(gateway, batch))
    return tuple(entries)


async def stat_path(gateway: AdbGateway, path: str) -> RemoteStat | None:
    """Observe one path with a numeric shell stat."""
    entries = await stat_chain(gateway, [path])
    return entries[0].stat if entries else None


async def touch_mtime(gateway: AdbGateway, path: str, seconds: int) -> bool:
    """Set a whole-second UTC mtime through toybox touch."""
    shell = gateway.shell
    result: ShellResult = await shell(f"touch -d @{seconds} {quote(path)} 2>/dev/null")
    return result.status == 0


async def dd_slice(
    gateway: AdbGateway,
    path: str,
    offset: int,
    size: int,
    *,
    bytewise: bool,
) -> bytes:
    """Read an exact byte range with dd and no text decoding."""
    shell = gateway.shell
    skip = f"bs=1 skip={offset} count={size}" if bytewise else f"bs=65536 skip={offset} count={size}"
    flags = "" if bytewise else " iflag=skip_bytes,count_bytes"
    command = f"dd if={quote(path)} {skip}{flags} 2>/dev/null"
    result: ShellResult = await shell(command, expect_status=False)
    return result.output


async def make_directory(gateway: AdbGateway, path: str) -> bool:
    """Create one directory; return whether it was created now."""
    shell = gateway.shell
    result: ShellResult = await shell(f"mkdir {quote(path)} 2>/dev/null")
    return result.status == 0


async def remove_file(gateway: AdbGateway, path: str) -> bool:
    """Remove exactly one regular path without recursion."""
    shell = gateway.shell
    result: ShellResult = await shell(f"rm {quote(path)} 2>/dev/null")
    return result.status == 0


async def remove_directory(gateway: AdbGateway, path: str) -> bool:
    """Remove exactly one empty owned directory."""
    shell = gateway.shell
    result: ShellResult = await shell(f"rmdir {quote(path)} 2>/dev/null")
    return result.status == 0


async def hardlink(gateway: AdbGateway, source: str, target: str) -> ShellResult:
    """Create a no-replace hard link."""
    shell = gateway.shell
    result: ShellResult = await shell(f"ln {quote(source)} {quote(target)} 2>&1")
    return result


async def _ensure_directory_batch(gateway: AdbGateway, paths: Sequence[str]) -> None:
    """Create one bounded batch of missing absolute directory prefixes."""
    shell = gateway.shell
    statements = ["i=0"]
    for path in paths:
        quoted = quote(path)
        statements.append(f"p={quoted}")
        statements.append(
            'if [ -d "$p" ]; then rc=0; elif mkdir "$p" 2>/dev/null; then rc=1; '
            'elif [ -d "$p" ]; then rc=0; else rc=2; fi'
        )
        statements.append('printf \'M%s\\t%s\\n\' "$i" "$rc"')
        statements.append("i=$((i+1))")
    result: ShellResult = await shell("; ".join(statements))
    if result.status != 0:
        raise AdbIOError(f"directory creation failed: {_decode(result).strip()}")
    created = 0
    for line in _decode(result).splitlines():
        parts = line.split("\t")
        if len(parts) != 2 or not parts[0].startswith("M"):
            raise AdbProtocolError(f"malformed mkdir result: {line!r}")
        try:
            index = int(parts[0][1:])
            code = int(parts[1])
        except ValueError as error:
            raise AdbProtocolError(f"malformed mkdir result: {line!r}") from error
        if index != created or index >= len(paths):
            raise AdbProtocolError("directory creation returned an unexpected index")
        if code == 2:
            raise AdbIOError(f"could not create directory: {paths[index]}")
        created += 1
    if created != len(paths):
        raise AdbProtocolError("directory creation returned an incomplete result")


async def ensure_directories(gateway: AdbGateway, paths: Sequence[str]) -> None:
    """Create missing absolute directory prefixes (parents must exist)."""
    if not paths:
        return
    for batch in _path_batches(paths):
        await _ensure_directory_batch(gateway, batch)


async def probe_capabilities(gateway: AdbGateway) -> frozenset[str]:
    """Return the POSIX tools required by the transport."""
    shell = gateway.shell
    result: ShellResult = await shell(
        "missing=''; for c in stat readlink dd touch ln mkdir rm rmdir cat; do "
        'command -v "$c" >/dev/null 2>&1 || missing="$missing $c"; done; printf \'%s\' "$missing"'
    )
    if result.status != 0:
        raise AdbIOError("capability probe failed")
    missing = _decode(result).split()
    return frozenset(missing)


async def probe_stat_format(gateway: AdbGateway, root: str) -> bool:
    """Verify that numeric stat facts can be observed on the target filesystem."""
    try:
        observed = await stat_path(gateway, root)
    except (AdbAccessError, AdbNotFoundError):
        return False
    return observed is not None and observed.is_directory


async def probe_dd(gateway: AdbGateway, probe_path: str) -> tuple[bool, bool]:
    """Probe byte-range and ``iflag`` dd modes in an owned probe file."""
    expected = b"234"
    bytewise = await dd_slice(gateway, probe_path, 2, 3, bytewise=True)
    if bytewise != expected:
        return False, False
    fast = await dd_slice(gateway, probe_path, 2, 3, bytewise=False)
    return True, fast == expected


async def probe_mtime(gateway: AdbGateway, probe_path: str, seconds: int) -> bool:
    """Probe whether touch and stat round-trip a whole-second timestamp."""
    if not await touch_mtime(gateway, probe_path, seconds):
        return False
    observed = await stat_path(gateway, probe_path)
    return observed is not None and observed.mtime == seconds


async def remove_checked(gateway: AdbGateway, path: str, expected: RemoteStat) -> int:
    """Re-check type and facts and unlink in one shell procedure.

    Returns a transport-neutral status code: 0 success, 2 absent, 3 stale,
    4 unsafe/not regular, 5 unlink failed.
    """
    shell = gateway.shell
    quoted = quote(path)
    facts = [
        f'[ "$1" = "{expected.dev}" ]' if expected.dev is not None else "",
        f'[ "$2" = "{expected.ino}" ]' if expected.ino is not None else "",
        f'[ "$4" = "{expected.size}" ]',
        f'[ "$5" = "{expected.mtime}" ]',
    ]
    condition = " && ".join(part for part in facts if part) or "true"
    script = (
        f"p={quoted}; "
        f'if [ -L "$p" ] || [ ! -f "$p" ]; then rc=4; '
        f"elif out=$(stat -c '{STAT_FORMAT}' \"$p\" 2>/dev/null); then "
        f"set -- $out; if {condition}; then "
        f'if rm "$p" 2>/dev/null; then rc=0; else rc=5; fi; '
        f"else rc=3; fi; else rc=2; fi; "
        "printf 'SYNCOPE_REMOVE:%s\\n' \"$rc\""
    )
    result: ShellResult = await shell(script)
    if result.status != 0:
        raise AdbIOError(f"remove procedure failed: {_decode(result).strip()}")
    text = _decode_bytes(result.output)
    for line in reversed(text.splitlines()):
        if line.startswith("SYNCOPE_REMOVE:"):
            try:
                return int(line.split(":", 1)[1])
            except ValueError as error:
                raise AdbProtocolError(f"malformed remove result: {line!r}") from error
    raise AdbProtocolError("remove procedure did not return a status")


async def exclusive_publish(
    gateway: AdbGateway,
    staging: str,
    target: str,
    *,
    size: int,
    mtime: int,
) -> int:
    """Create the final path exclusively and copy staging through fd 3.

    Returns 0 on a verified copy, 1 when the target already exists, 2 when the
    copy or reopen failed after creation, 3 when the timestamp could not be set,
    4 when read-back did not match and 6 when exclusive creation failed without
    creating the target. Results 2-4 are partial-file outcomes.
    """
    shell = gateway.shell
    staged = quote(staging)
    final = quote(target)
    script = (
        f"if ( set -C; : > {final} ) 2>/dev/null; then "
        f"if exec 3>> {final}; then "
        f"if cat {staged} >&3; then "
        "exec 3>&-; "
        f"if touch -d @{mtime} {final} 2>/dev/null; then "
        f"set -- $(stat -c '{STAT_FORMAT}' {final} 2>/dev/null); "
        f'if [ "$4" = "{size}" ] && [ "$5" = "{mtime}" ]; then '
        "printf 'SYNCOPE_PUBLISH:0\\n'; else printf 'SYNCOPE_PUBLISH:4\\n'; fi; "
        "else printf 'SYNCOPE_PUBLISH:3\\n'; fi; "
        "else exec 3>&-; printf 'SYNCOPE_PUBLISH:2\\n'; fi; "
        "else printf 'SYNCOPE_PUBLISH:2\\n'; fi; "
        "else if [ -e {final} ] || [ -L {final} ]; then printf 'SYNCOPE_PUBLISH:1\\n'; "
        "else printf 'SYNCOPE_PUBLISH:6\\n'; fi; fi"
    )
    result: ShellResult = await shell(script)
    if result.status != 0:
        raise AdbIOError(f"exclusive publication failed: {_decode(result).strip()}")
    text = _decode_bytes(result.output)
    for line in reversed(text.splitlines()):
        if line.startswith("SYNCOPE_PUBLISH:"):
            try:
                return int(line.split(":", 1)[1])
            except ValueError as error:
                raise AdbProtocolError(f"malformed publication result: {line!r}") from error
    raise AdbProtocolError("exclusive publication did not return a status")
