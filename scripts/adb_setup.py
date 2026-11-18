#!/usr/bin/env python3
"""Explicit ADB connectivity setup for Syncope.

This CLI is the only place that shells out to platform-tools ``adb``. File
operations never import or invoke it. It never downloads adb, never runs
``kill-server`` and never binds the server to a public interface.
"""

from __future__ import annotations

import argparse
import getpass
import locale
import math
import shutil
import subprocess
import sys

DEFAULT_ADB = "adb"
DEFAULT_TIMEOUT = 30.0
MIN_PORT = 1
MAX_PORT = 65535
CONNECT_FAILURE_PREFIXES = ("cannot connect to", "failed to connect to", "unable to connect to")


class SetupError(Exception):
    """A user-facing setup failure."""


def validate_port(value: str) -> int:
    """Parse a TCP port without accepting ranges or shell fragments."""
    try:
        port = int(value, 10)
    except ValueError as error:
        raise argparse.ArgumentTypeError("port must be an integer") from error
    if not MIN_PORT <= port <= MAX_PORT:
        raise argparse.ArgumentTypeError(f"port must be in {MIN_PORT}..{MAX_PORT}")
    return port


def validate_timeout(value: str) -> float:
    """Parse a positive finite timeout in seconds."""
    try:
        timeout = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("timeout must be a number") from error
    if not math.isfinite(timeout) or timeout <= 0:
        raise argparse.ArgumentTypeError("timeout must be positive and finite")
    return timeout


def split_address(value: str) -> tuple[str, int]:
    """Split ``host:port`` and reject wildcard bind addresses."""
    host, separator, raw_port = value.rpartition(":")
    if not separator or not host:
        raise SetupError("address must be HOST:PORT")
    host = host.strip("[]")
    if host in {"", "0.0.0.0", "::", "*"}:
        raise SetupError("wildcard addresses are not allowed")
    if any(ord(char) < 33 for char in host):
        raise SetupError("address host contains control or whitespace characters")
    try:
        port = int(raw_port, 10)
    except ValueError as error:
        raise SetupError("address port must be an integer") from error
    if not MIN_PORT <= port <= MAX_PORT:
        raise SetupError(f"address port must be in {MIN_PORT}..{MAX_PORT}")
    return host, port


def resolve_adb(binary: str) -> str:
    """Resolve an installed adb executable; never download one."""
    resolved = shutil.which(binary)
    if resolved is None:
        raise SetupError(f"adb executable was not found: {binary}")
    return resolved


def _decode_adb_output(data: bytes) -> str:
    """Decode adb output, which is UTF-8 even on non-UTF-8 Windows locales."""
    for encoding in ("utf-8", locale.getpreferredencoding(False)):
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", errors="replace")


def _run(adb: str, args: list[str], *, timeout: float, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run adb with an argument list and without a shell."""
    try:
        completed = subprocess.run(
            [adb, *args],
            input=None if stdin is None else stdin.encode("utf-8"),
            capture_output=True,
            timeout=timeout,
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise SetupError(f"adb {' '.join(args)} timed out after {timeout:g}s") from error
    except OSError as error:
        raise SetupError(f"could not start adb: {error}") from error
    return subprocess.CompletedProcess(
        completed.args,
        completed.returncode,
        _decode_adb_output(completed.stdout or b""),
        _decode_adb_output(completed.stderr or b""),
    )


def _checked(adb: str, args: list[str], *, timeout: float, stdin: str | None = None) -> str:
    """Run adb and return stdout, raising ``SetupError`` on a non-zero exit."""
    result = _run(adb, args, timeout=timeout, stdin=stdin)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise SetupError(f"adb {' '.join(args)} failed" + (f": {detail}" if detail else ""))
    return result.stdout


def _status(adb: str, *, timeout: float) -> str:
    """Return the current ``adb devices -l`` output."""
    return _checked(adb, ["devices", "-l"], timeout=timeout)


def _usb_serials(adb: str, *, timeout: float) -> list[str]:
    """Return USB transport serials from the current device list."""
    output = _status(adb, timeout=timeout)
    serials: list[str] = []
    for line in output.splitlines():
        if not line.strip() or line.startswith("List of devices attached"):
            continue
        fields = line.split()
        if not fields:
            continue
        serial = fields[0]
        if ":" in serial:
            continue
        serials.append(serial)
    return serials


def _require_serial(adb: str, serial: str | None, *, timeout: float) -> str:
    """Resolve an explicit serial or infer it from exactly one USB device."""
    if serial:
        return serial
    serials = _usb_serials(adb, timeout=timeout)
    if not serials:
        raise SetupError("no USB device is connected")
    if len(serials) > 1:
        raise SetupError("several USB devices are connected; pass an explicit --serial")
    return serials[0]


def command_start_server(adb: str, timeout: float) -> None:
    """Start the local ADB server without restarting an existing one."""
    _checked(adb, ["start-server"], timeout=timeout)
    print("ADB server started")


def command_status(adb: str, timeout: float) -> None:
    """Print connected transport identifiers and their states."""
    print(_status(adb, timeout=timeout), end="")


def command_pair(adb: str, timeout: float, pair_address: str) -> None:
    """Pair a wireless-debugging endpoint using an interactive code."""
    host, port = split_address(pair_address)
    code = getpass.getpass(f"Wireless debugging pairing code for {host}:{port}: ").strip()
    if not code:
        raise SetupError("pairing code must not be empty")
    _checked(adb, ["pair", f"{host}:{port}"], timeout=timeout, stdin=f"{code}\n")
    print(f"Paired with {host}:{port}")


def _connect(adb: str, target: str, *, timeout: float) -> str:
    """Run ``adb connect`` and reject transports adb reports as unreachable."""
    output = _checked(adb, ["connect", target], timeout=timeout)
    text = output.strip()
    first_line = text.splitlines()[0].lower() if text else ""
    if first_line.startswith(CONNECT_FAILURE_PREFIXES):
        raise SetupError(
            f"{text}\nWireless debugging must be enabled on the device and the port must match the one shown there."
        )
    return output


def command_connect(adb: str, timeout: float, address: str) -> None:
    """Connect to an already paired wireless transport."""
    host, port = split_address(address)
    output = _connect(adb, f"{host}:{port}", timeout=timeout)
    print(output, end="")


def command_disconnect(adb: str, timeout: float, address: str) -> None:
    """Disconnect exactly one transport."""
    host, port = split_address(address)
    output = _checked(adb, ["disconnect", f"{host}:{port}"], timeout=timeout)
    print(output, end="")


def command_usb(adb: str, timeout: float, serial: str | None) -> None:
    """Ask one device to return from TCP/IP to USB transport."""
    selected = _require_serial(adb, serial, timeout=timeout)
    _checked(adb, ["-s", selected, "usb"], timeout=timeout)
    print(f"Requested USB mode for {selected}")


def command_usb_tcpip(
    adb: str,
    timeout: float,
    *,
    serial: str | None,
    device_host: str,
    device_port: int,
    confirmed: bool,
) -> None:
    """Switch one USB device to legacy TCP/IP and verify the new transport."""
    if not confirmed:
        raise SetupError(
            "USB -> tcpip changes the device network mode; pass --yes to confirm. "
            "Use only a trusted network: legacy ADB over TCP is not TLS pairing."
        )
    selected = _require_serial(adb, serial, timeout=timeout)
    host, _ = split_address(f"{device_host}:{device_port}")
    _checked(adb, ["-s", selected, "tcpip", str(device_port)], timeout=timeout)
    remote = f"{host}:{device_port}"
    output = _connect(adb, remote, timeout=timeout)
    print(output, end="")
    state = _checked(adb, ["-s", remote, "get-state"], timeout=timeout).strip()
    if state != "device":
        raise SetupError(f"tcpip transport is not ready: {state}")
    try:
        identity = _checked(adb, ["-s", remote, "get-serialno"], timeout=timeout).strip()
    except SetupError as error:
        raise SetupError(f"could not verify tcpip transport identity: {error}") from error
    if identity != selected:
        raise SetupError(f"tcpip transport identity mismatch: {identity} != {selected}")
    print(f"TCP/IP transport ready: {remote}")
    print("Use the device serial or this transport identifier explicitly in Syncope.")
    print("Disable the mode later with: adb -s SERIAL usb")


def _configure_output() -> None:
    """Write UTF-8 so adb messages stay readable in piped terminals too."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def build_parser() -> argparse.ArgumentParser:
    """Build the explicit setup CLI."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adb", default=DEFAULT_ADB, help="path or name of platform-tools adb")
    parser.add_argument("--timeout", type=validate_timeout, default=DEFAULT_TIMEOUT, help="per-command timeout")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("start-server", help="start the local ADB server idempotently")
    sub.add_parser("status", help="show transport identifiers and states")

    pair = sub.add_parser("pair", help="pair Wireless debugging (code is read from stdin)")
    pair.add_argument("--pair-address", required=True, help="wireless debugging pairing HOST:PORT")

    connect = sub.add_parser("connect", help="connect to an already paired wireless device")
    connect.add_argument("--address", required=True, help="wireless debugging connection HOST:PORT")

    disconnect = sub.add_parser("disconnect", help="disconnect one transport")
    disconnect.add_argument("--address", required=True, help="transport HOST:PORT")

    usb = sub.add_parser("usb", help="return a device to USB transport")
    usb.add_argument("--serial", default=None, help="USB device serial")

    tcpip = sub.add_parser("usb-tcpip", help="explicitly switch one USB device to legacy TCP/IP")
    tcpip.add_argument("--serial", default=None, help="USB device serial")
    tcpip.add_argument("--device-host", required=True, help="device IP or hostname")
    tcpip.add_argument("--device-port", type=validate_port, default=5555, help="device TCP port")
    tcpip.add_argument("--yes", action="store_true", help="confirm the network mode change")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run one setup action and return a process exit code."""
    _configure_output()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        adb = resolve_adb(args.adb)
        if args.command == "start-server":
            command_start_server(adb, args.timeout)
        elif args.command == "status":
            command_status(adb, args.timeout)
        elif args.command == "pair":
            command_pair(adb, args.timeout, args.pair_address)
        elif args.command == "connect":
            command_connect(adb, args.timeout, args.address)
        elif args.command == "disconnect":
            command_disconnect(adb, args.timeout, args.address)
        elif args.command == "usb":
            command_usb(adb, args.timeout, args.serial)
        elif args.command == "usb-tcpip":
            command_usb_tcpip(
                adb,
                args.timeout,
                serial=args.serial,
                device_host=args.device_host,
                device_port=args.device_port,
                confirmed=args.yes,
            )
        else:
            parser.error(f"unknown command: {args.command}")
    except SetupError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
