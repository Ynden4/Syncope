"""Explicit deletion commands and their JSON/text projections."""

from __future__ import annotations

import argparse

from syncope.application.deletion.errors import DeletionConfirmationRequiredError
from syncope.application.deletion.models import DeletionResult
from syncope.application.errors import InvalidRequestError
from syncope.ui.cli import render
from syncope.ui.cli.commands.common import _require_plan_id, open_runtime
from syncope.ui.cli.parser import _catalog_device_id, _catalog_track_id, _playlist_id


def _deletion_exit(result: DeletionResult) -> int:
    return render.EXIT_OK if result["complete"] else render.EXIT_PARTIAL


def _print_plan(result: DeletionResult, *, as_json: bool) -> None:
    if as_json:
        print(render.dump_json(result))
    else:
        print(render.format_deletion_result(result))


def _print_result(result: DeletionResult, *, as_json: bool) -> None:
    if as_json:
        print(render.dump_json(result))
    else:
        print(render.format_deletion_result(result))


async def _delete_omni(args: argparse.Namespace) -> int:
    async with open_runtime(config_path=args.config, execute=True, with_deletion=True) as runtime:
        if runtime.deletion is None:
            raise InvalidRequestError("deletion is unavailable in this runtime")
        artifact = await runtime.deletion.plan_omni_track(
            _catalog_track_id(args.track_id),
            matched_copies=args.matched_copies,
            matching_min_score=args.matching_min_score,
            playlist_unsupported=args.playlist_unsupported,
            allow_offline_playlists=args.allow_offline_playlists,
        )
        if not getattr(args, "confirm", False):
            _print_plan(await runtime.deletion.inspect(artifact.plan_id), as_json=args.json)
            return render.EXIT_OK
        result = await runtime.deletion.apply(artifact.plan_id, confirmed=True)
    _print_result(result, as_json=args.json)
    return _deletion_exit(result)


async def _delete_track_device(args: argparse.Namespace) -> int:
    async with open_runtime(config_path=args.config, execute=True, with_deletion=True) as runtime:
        if runtime.deletion is None:
            raise InvalidRequestError("deletion is unavailable in this runtime")
        artifact = await runtime.deletion.plan_track_device(
            _catalog_track_id(args.track_id),
            _catalog_device_id(args.device),
            args.path,
        )
        if not getattr(args, "confirm", False):
            _print_plan(await runtime.deletion.inspect(artifact.plan_id), as_json=args.json)
            return render.EXIT_OK
        result = await runtime.deletion.apply(artifact.plan_id, confirmed=True)
    _print_result(result, as_json=args.json)
    return _deletion_exit(result)


async def _delete_playlist_device(args: argparse.Namespace) -> int:
    async with open_runtime(config_path=args.config, execute=True, with_deletion=True) as runtime:
        if runtime.deletion is None:
            raise InvalidRequestError("deletion is unavailable in this runtime")
        artifact = await runtime.deletion.plan_playlist_device(_playlist_id(args.playlist_id))
        if not getattr(args, "confirm", False):
            _print_plan(await runtime.deletion.inspect(artifact.plan_id), as_json=args.json)
            return render.EXIT_OK
        result = await runtime.deletion.apply(artifact.plan_id, confirmed=True)
    _print_result(result, as_json=args.json)
    return _deletion_exit(result)


async def _delete_apply(args: argparse.Namespace) -> int:
    plan_id = _require_plan_id(args.plan_id)
    async with open_runtime(config_path=args.config, execute=True, with_deletion=True) as runtime:
        if runtime.deletion is None:
            raise InvalidRequestError("deletion is unavailable in this runtime")
        result = await runtime.deletion.apply(plan_id, confirmed=args.confirm)
    _print_result(result, as_json=args.json)
    return _deletion_exit(result)


async def _delete_resume(args: argparse.Namespace) -> int:
    plan_id = _require_plan_id(args.plan_id)
    async with open_runtime(config_path=args.config, execute=True, with_deletion=True) as runtime:
        if runtime.deletion is None:
            raise InvalidRequestError("deletion is unavailable in this runtime")
        result = await runtime.deletion.resume(plan_id, confirmed=args.confirm)
    _print_result(result, as_json=args.json)
    return _deletion_exit(result)


async def _delete_inspect(args: argparse.Namespace) -> int:
    plan_id = _require_plan_id(args.plan_id)
    async with open_runtime(
        config_path=args.config,
        execute=args.observe,
        with_devices=args.observe,
        with_deletion=True,
    ) as runtime:
        if runtime.deletion is None:
            raise InvalidRequestError("deletion is unavailable in this runtime")
        result = await runtime.deletion.inspect(plan_id, observe=args.observe)
    _print_result(result, as_json=args.json)
    return render.EXIT_OK


async def _delete_db_track(args: argparse.Namespace) -> int:
    if not args.confirm:
        raise DeletionConfirmationRequiredError("track DB deletion requires --confirm")
    async with open_runtime(
        config_path=args.config,
        execute=getattr(args, "confirm", False),
        with_devices=False,
        with_deletion=True,
    ) as runtime:
        if runtime.deletion is None:
            raise InvalidRequestError("deletion is unavailable in this runtime")
        result = await runtime.deletion.delete_track_db(_catalog_track_id(args.track_id), confirmed=args.confirm)
    if args.json:
        print(render.dump_json(result))
    else:
        print(render.format_delete_db(result))
    return render.EXIT_OK


async def _delete_db_playlist(args: argparse.Namespace) -> int:
    if not args.confirm:
        raise DeletionConfirmationRequiredError("playlist DB deletion requires --confirm")
    async with open_runtime(
        config_path=args.config,
        execute=getattr(args, "confirm", False),
        with_devices=False,
        with_deletion=True,
    ) as runtime:
        if runtime.deletion is None:
            raise InvalidRequestError("deletion is unavailable in this runtime")
        result = await runtime.deletion.delete_playlist_db(_playlist_id(args.playlist_id), confirmed=args.confirm)
    if args.json:
        print(render.dump_json(result))
    else:
        print(render.format_delete_db(result))
    return render.EXIT_OK


__all__ = [
    "_delete_apply",
    "_delete_db_playlist",
    "_delete_db_track",
    "_delete_inspect",
    "_delete_omni",
    "_delete_playlist_device",
    "_delete_resume",
    "_delete_track_device",
]
