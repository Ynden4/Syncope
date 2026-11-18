"""Tests for the explicit ADB setup CLI."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "adb_setup.py"


def load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("adb_setup", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch) -> tuple[ModuleType, list[tuple[list[str], str | None]]]:
    module = load_module()
    calls: list[tuple[list[str], str | None]] = []

    def run(adb: str, args: list[str], *, timeout: float, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        calls.append(([adb, *args], stdin))
        if args and args[0] == "devices":
            output = "List of devices attached\nSERIAL\tdevice\n"
        elif args and args[-1] in {"get-state", "get-serialno"}:
            output = "device\n" if args[-1] == "get-state" else "USB1\n"
        else:
            output = "ok\n"
        return subprocess.CompletedProcess([adb, *args], 0, output, "")

    monkeypatch.setattr(module, "_run", run)
    monkeypatch.setattr(module.shutil, "which", lambda value: "/fake/adb")
    return module, calls


def test_start_server_and_status_do_not_kill_or_reconfigure(setup: tuple[ModuleType, list]) -> None:
    module, calls = setup
    assert module.main(["start-server"]) == 0
    assert calls == [(["/fake/adb", "start-server"], None)]

    calls.clear()
    assert module.main(["status"]) == 0
    assert calls[0][0] == ["/fake/adb", "devices", "-l"]


def test_pair_code_goes_to_stdin_not_argv(
    setup: tuple[ModuleType, list], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, calls = setup
    monkeypatch.setattr(module.getpass, "getpass", lambda prompt: "123456")

    assert module.main(["pair", "--pair-address", "192.0.2.10:37000"]) == 0

    assert calls[0][0] == ["/fake/adb", "pair", "192.0.2.10:37000"]
    assert calls[0][1] == "123456\n"
    assert "123456" not in " ".join(calls[0][0])
    captured = capsys.readouterr()
    assert "123456" not in captured.out
    assert "123456" not in captured.err


def test_connect_uses_the_explicit_connection_address(setup: tuple[ModuleType, list]) -> None:
    module, calls = setup
    assert module.main(["connect", "--address", "192.0.2.10:5555"]) == 0
    assert calls[0][0] == ["/fake/adb", "connect", "192.0.2.10:5555"]


def test_adb_output_is_decoded_as_utf8() -> None:
    module = load_module()
    message = "Подключение не установлено, т.к. конечный компьютер отверг запрос на подключение. (10061)"
    assert module._decode_adb_output(message.encode("utf-8")) == message


def test_run_decodes_raw_utf8_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_module()
    message = "Подключение не установлено (10061)"

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(command, 0, message.encode("utf-8"), b"")

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    result = module._run("/fake/adb", ["connect", "192.0.2.10:5555"], timeout=5.0)

    assert result.stdout == message


def test_connect_failure_is_reported_as_readable_error(
    setup: tuple[ModuleType, list], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, calls = setup
    message = "cannot connect to 192.0.2.10:5555: Подключение не установлено (10061)\n"

    def run(adb: str, args: list[str], *, timeout: float, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        calls.append(([adb, *args], stdin))
        return subprocess.CompletedProcess([adb, *args], 0, message, "")

    monkeypatch.setattr(module, "_run", run)
    assert module.main(["connect", "--address", "192.0.2.10:5555"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "cannot connect to 192.0.2.10:5555: Подключение не установлено (10061)" in captured.err
    assert "Wireless debugging must be enabled" in captured.err


def test_usb_tcpip_requires_confirmation_and_verifies_identity(setup: tuple[ModuleType, list]) -> None:
    module, calls = setup

    assert module.main(["usb-tcpip", "--serial", "USB1", "--device-host", "192.0.2.10"]) == 1
    assert calls == []

    assert (
        module.main(["usb-tcpip", "--serial", "USB1", "--device-host", "192.0.2.10", "--device-port", "5555", "--yes"])
        == 0
    )
    assert calls[0][0] == ["/fake/adb", "-s", "USB1", "tcpip", "5555"]
    assert calls[1][0] == ["/fake/adb", "connect", "192.0.2.10:5555"]
    assert calls[2][0] == ["/fake/adb", "-s", "192.0.2.10:5555", "get-state"]
    assert calls[3][0] == ["/fake/adb", "-s", "192.0.2.10:5555", "get-serialno"]


def test_multiple_usb_devices_require_explicit_serial(
    setup: tuple[ModuleType, list], monkeypatch: pytest.MonkeyPatch
) -> None:
    module, calls = setup

    def run(adb: str, args: list[str], *, timeout: float, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        calls.append(([adb, *args], stdin))
        return subprocess.CompletedProcess([adb, *args], 0, "List of devices attached\nA\tdevice\nB\tdevice\n", "")

    monkeypatch.setattr(module, "_run", run)
    assert module.main(["usb"]) == 1
    assert calls[0][0] == ["/fake/adb", "devices", "-l"]


def test_wildcard_addresses_are_rejected(setup: tuple[ModuleType, list]) -> None:
    module, calls = setup
    assert module.main(["connect", "--address", "0.0.0.0:5555"]) == 1
    assert calls == []


def test_setup_does_not_import_the_transport() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    assert "syncope.infra.adb" not in source
    assert "from syncope" not in source
