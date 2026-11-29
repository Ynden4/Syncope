"""Composition of the YAML-backed read-only device registry (ADR-0026).

The configuration is frozen for the lifetime of the process: editing YAML while
a scan runs affects only the next launch. A device with a broken layout is
shown with its `config_error` instead of breaking the whole registry view.
"""

from __future__ import annotations

import hashlib
import json

from syncope.application.devices.ports import DeviceRegistryProtocol
from syncope.application.dto.devices import AdbScanOptions, DeviceEntry, ScanOptions
from syncope.application.errors import UnknownDeviceError
from syncope.config.converters import adb_options, build_domain_device
from syncope.config.errors import ConfigValidationError
from syncope.config.models import AppConfig, DeviceConfig
from syncope.config.pairs import DirectoryPairsConfig
from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot, path_key
from syncope.exceptions import DomainError


def scan_options(config: AppConfig, descriptor: DeviceConfig) -> ScanOptions:
    """Freeze the effective worker/progress/ADB options for one device."""
    adb = adb_options(config)
    return ScanOptions(
        workers=descriptor.scan_workers,
        progress_interval=descriptor.progress_interval_seconds,
        adb=AdbScanOptions(
            host=adb.host,
            port=adb.port,
            connect_timeout=adb.connect_timeout,
            read_timeout=adb.read_timeout,
            write_timeout=adb.write_timeout,
            max_connections=adb.max_connections,
        )
        if descriptor.kind == "android"
        else None,
    )


def _fingerprint(
    descriptor: DeviceConfig,
    options: ScanOptions,
    device: Device | None,
    *,
    roots: tuple[DeviceRoot, ...] = (),
    target_root: DeviceRoot | None = None,
    playlist_target_root: DeviceRoot | None = None,
    target_raw: str | None = None,
    playlist_target_raw: str | None = None,
) -> str:
    payload = {
        "descriptor": descriptor.model_dump(mode="json"),
        "options": {
            "workers": options.workers,
            "progress_interval": options.progress_interval,
            "adb": None
            if options.adb is None
            else {
                "host": options.adb.host,
                "port": options.adb.port,
                "connect_timeout": options.adb.connect_timeout,
                "read_timeout": options.adb.read_timeout,
                "write_timeout": options.adb.write_timeout,
                "max_connections": options.adb.max_connections,
            },
        },
        "roots": [(root.slot, root.raw, sorted(role.value for role in root.roles)) for root in roots],
        "excluded": [] if device is None else [(root.slot, root.raw) for root in device.excluded],
        "target": None
        if target_root is None and target_raw is None
        else ([target_root.slot, target_root.raw] if target_root is not None else target_raw),
        "playlist_target": None
        if playlist_target_root is None and playlist_target_raw is None
        else (
            [playlist_target_root.slot, playlist_target_root.raw]
            if playlist_target_root is not None
            else playlist_target_raw
        ),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def build_entry(config: AppConfig, pairs: DirectoryPairsConfig, descriptor: DeviceConfig) -> DeviceEntry:
    """Build one registry entry, capturing a per-device configuration error."""
    options = scan_options(config, descriptor)
    kind = DeviceKind(descriptor.kind)
    serial = getattr(descriptor, "serial", None)
    device: Device | None = None
    config_error: str | None = None
    if descriptor.enabled:
        try:
            device = build_domain_device(descriptor, pairs)
        except (ConfigValidationError, DomainError) as exc:
            config_error = str(exc)
    playlist_target_root: DeviceRoot | None
    if device is not None:
        roots = device.roots
        excluded = device.excluded
        target_root: DeviceRoot | None = device.target_root
        playlist_target_root = device.playlist_target_root
    else:
        roots = tuple(
            DeviceRoot(raw=pair.paths[descriptor.id], slot=pair.slot, roles=frozenset(pair.roles_for(descriptor.id)))
            for pair in pairs.pairs
            if descriptor.id in pair.paths
        )
        excluded = tuple(
            DeviceRoot(raw=raw, slot=pair.slot)
            for pair in pairs.pairs
            for raw in pair.excluded.root.get(descriptor.id, ())
        )
        target = pairs.targets.root.get(descriptor.id)
        target_root = next(
            (root for root in roots if target is not None and path_key(kind, root.raw) == path_key(kind, target)),
            None,
        )
        playlist_target = pairs.playlist_targets.root.get(descriptor.id)
        playlist_target_root = next(
            (
                root
                for root in roots
                if playlist_target is not None and path_key(kind, root.raw) == path_key(kind, playlist_target)
            ),
            None,
        )
    return DeviceEntry(
        device_id=DeviceId(descriptor.id),
        name=descriptor.name,
        kind=kind,
        enabled=descriptor.enabled,
        roots=roots,
        target_root=target_root,
        excluded=excluded,
        options=options,
        fingerprint=_fingerprint(
            descriptor,
            options,
            device,
            roots=roots,
            target_root=target_root,
            playlist_target_root=playlist_target_root,
            target_raw=pairs.targets.root.get(descriptor.id),
            playlist_target_raw=pairs.playlist_targets.root.get(descriptor.id),
        ),
        serial=serial,
        device=device,
        config_error=config_error,
        playlist_target_root=playlist_target_root,
    )


class YamlDeviceRegistry(DeviceRegistryProtocol):
    """Frozen registry built once from the loaded configuration."""

    def __init__(self, config: AppConfig, pairs: DirectoryPairsConfig) -> None:
        self._entries = tuple(build_entry(config, pairs, descriptor) for descriptor in config.devices.items)
        self._by_id = {entry.device_id.value: entry for entry in self._entries}

    def list(self) -> tuple[DeviceEntry, ...]:
        """Every configured device in configuration order, including disabled ones."""
        return self._entries

    def get(self, device_id: DeviceId) -> DeviceEntry:
        """One entry or `UnknownDeviceError`."""
        entry = self._by_id.get(device_id.value)
        if entry is None:
            raise UnknownDeviceError(f"unknown device id: {device_id.value!r}")
        return entry
