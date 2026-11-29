"""Device registry commands."""

from __future__ import annotations

import argparse

from syncope.application.dto.serialization import card_to_dict
from syncope.domain.devices.models import DeviceId
from syncope.ui.cli import render
from syncope.ui.cli.commands.common import open_runtime


async def _devices_list(args: argparse.Namespace) -> int:
    async with open_runtime(config_path=args.config) as runtime:
        cards = await runtime.device_catalog.list_devices()
    if args.json:
        print(render.dump_json(render.devices_json(cards)))
    else:
        for card in cards:
            print(render.format_device_line(card))
    return render.EXIT_OK


async def _devices_show(args: argparse.Namespace) -> int:
    async with open_runtime(config_path=args.config) as runtime:
        card = await runtime.device_catalog.show_device(DeviceId(args.device_id))
    if args.json:
        print(render.dump_json(card_to_dict(card)))
    else:
        print(render.format_device_card(card))
    return render.EXIT_OK


__all__ = ["_devices_list", "_devices_show"]
