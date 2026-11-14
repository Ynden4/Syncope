"""Subprocess entry point injecting transports through the existing runtime API."""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import asynccontextmanager

import syncope.main as application_cli
from factories.application import FakeDevice, FakeProvider, locations
from syncope.bootstrap.runtime import open_runtime
from syncope.domain.devices.scan import ScanIssue, ScanIssueKind, ScanResult


class HoldingDevice:
    async def full_scan(self, *, on_progress=None) -> ScanResult:
        # This line is the handshake: running is committed before full_scan.
        print(f"TRANSPORT_READY {os.getpid()}", file=sys.stderr, flush=True)
        await asyncio.Event().wait()
        return ScanResult(entries=())


def main() -> int:
    mode = sys.argv[1]
    provider = FakeProvider()
    if mode == "hold":
        provider.devices["pc"] = HoldingDevice()
    else:
        issues = (
            (ScanIssue(path=r"C:\Music\denied", kind=ScanIssueKind.ACCESS_DENIED, message="denied\nspoof"),)
            if mode == "partial"
            else ()
        )
        provider.devices["pc"] = FakeDevice(result=ScanResult(entries=locations("pc", 2), issues=issues))

    @asynccontextmanager
    async def injected_runtime(**kwargs):
        async with open_runtime(**kwargs, transports=provider) as runtime:
            yield runtime

    application_cli.open_runtime = injected_runtime
    return application_cli.main(sys.argv[2:])


if __name__ == "__main__":
    raise SystemExit(main())
