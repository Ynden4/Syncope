"""Subprocess CLI entry point with a persisted fake playlist world."""

from __future__ import annotations

import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import syncope.main as application_cli
from factories.application import FakeProvider
from factories.playlist_state import PlaylistState, StatePublisher, StateReader, StateTransport
from syncope.bootstrap.runtime import open_runtime


def main() -> int:
    raw_state = os.environ.get("SYNCOPE_FAKE_PLAYLIST_STATE")
    if not raw_state:
        print("SYNCOPE_FAKE_PLAYLIST_STATE is required", file=sys.stderr)
        return 2
    state = PlaylistState.load(Path(raw_state))
    provider = FakeProvider()
    for device_id in state.devices:
        provider.devices[device_id] = StateTransport(state, device_id)

    def reader_factory(entry, transport):
        del transport
        return StateReader(state, entry.device_id.value)

    def publisher_factory(device, transport):
        del transport
        return StatePublisher(state, device.device_id.value)

    @asynccontextmanager
    async def injected_runtime(**kwargs):
        async with open_runtime(
            **kwargs,
            transports=provider,
            playlist_reader_factory=reader_factory,
            playlist_publisher_factory=publisher_factory,
        ) as runtime:
            yield runtime

    application_cli.open_runtime = injected_runtime
    return application_cli.main(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
