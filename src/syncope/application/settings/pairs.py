"""Application-owned playlist pair values and their canonical digest."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PureWindowsPath
from types import MappingProxyType

from syncope.application.settings.enums import (
    MASTER_BIDIRECTIONAL,
    DuplicateMode,
    PlaylistMatchKind,
    PlaylistPairSource,
)
from syncope.domain.devices.models import DeviceKind, RootRole, device_path, path_key
from syncope.exceptions import DomainError


def infer_device_kind(raw: str) -> DeviceKind:
    """Infer the platform from a path spelling (Windows drive/UNC vs POSIX)."""
    return DeviceKind.WINDOWS if PureWindowsPath(raw).drive else DeviceKind.ANDROID


def _require_non_empty(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _validate_path(value: object, label: str) -> str:
    path = _require_non_empty(value, label)
    try:
        device_path(infer_device_kind(path), path)
    except DomainError as exc:
        raise ValueError(str(exc)) from exc
    return path


def _validate_confidence(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("confidence must be a number between 0 and 1 or null")
    confidence = float(value)
    if not 0 <= confidence <= 1:
        raise ValueError("confidence must be between 0 and 1")
    return confidence


def _validate_duplicates(value: object) -> DuplicateMode | None:
    if value is None:
        return None
    if value not in ("off", "report", "remove"):
        raise ValueError("duplicates must be off, report, remove or null")
    return value


@dataclass(frozen=True, slots=True)
class PlaylistRef:
    """Reference to one playlist copy on a device."""

    playlist_id: str | None
    path: str
    name: str
    duplicates: DuplicateMode | None = None

    def __post_init__(self) -> None:
        if self.playlist_id is not None:
            _require_non_empty(self.playlist_id, "playlist_id")
        object.__setattr__(self, "path", _validate_path(self.path, "path"))
        object.__setattr__(self, "name", _require_non_empty(self.name, "name"))
        object.__setattr__(self, "duplicates", _validate_duplicates(self.duplicates))


@dataclass(frozen=True, slots=True)
class PlaylistPair:
    """One playlist pair with an optional master device."""

    id: str
    name: str
    source: PlaylistPairSource
    matched_by: PlaylistMatchKind
    enabled: bool
    refs: Mapping[str, PlaylistRef]
    confidence: float | None = None
    master: str | None = None

    def __post_init__(self) -> None:
        _require_non_empty(self.id, "id")
        _require_non_empty(self.name, "name")
        if not isinstance(self.source, PlaylistPairSource):
            raise ValueError("source must be a PlaylistPairSource")
        if not isinstance(self.matched_by, PlaylistMatchKind):
            raise ValueError("matched_by must be a PlaylistMatchKind")
        if type(self.enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        if self.master is not None:
            _require_non_empty(self.master, "master")
        refs = dict(self.refs)
        if not refs:
            raise ValueError("a playlist pair must have at least one device reference")
        for device_id, ref in refs.items():
            _require_non_empty(device_id, "ref device id")
            if not isinstance(ref, PlaylistRef):
                raise ValueError("playlist pair references must be PlaylistRef values")
        if self.source is PlaylistPairSource.MANUAL:
            if self.matched_by is not PlaylistMatchKind.MANUAL:
                raise ValueError("manual playlist pairs must use matched_by=manual")
            if self.confidence is not None:
                raise ValueError("manual playlist pairs must have confidence=null")
        else:
            if self.matched_by is PlaylistMatchKind.MANUAL:
                raise ValueError("auto playlist pairs must use matched_by=name, content or created")
            if self.matched_by is PlaylistMatchKind.CREATED:
                if self.confidence is not None:
                    raise ValueError("created playlist pairs must have confidence=null")
            elif self.confidence is None:
                raise ValueError("auto playlist pairs require confidence")
        if self.master is not None and self.master != MASTER_BIDIRECTIONAL and self.master not in refs:
            raise ValueError(f"master {self.master!r} must be one of the pair's device references")
        keys: set[tuple[str, str]] = set()
        for device_id, ref in refs.items():
            key = (device_id, path_key(infer_device_kind(ref.path), ref.path))
            if key in keys:
                raise ValueError(f"playlist path {ref.path!r} is repeated within pair {self.id!r}")
            keys.add(key)
        object.__setattr__(self, "confidence", _validate_confidence(self.confidence))
        object.__setattr__(self, "refs", MappingProxyType(refs))


@dataclass(frozen=True, slots=True)
class PlaylistPairs:
    """Root value of `config/playlist_pairs.yaml`; the list may be empty."""

    schema_version: int
    pairs: tuple[PlaylistPair, ...]

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise ValueError("schema_version must be 1")
        pairs = tuple(self.pairs)
        ids = [pair.id for pair in pairs]
        if len(ids) != len(set(ids)):
            raise ValueError("playlist pair ids must be unique")
        seen: set[tuple[str, str]] = set()
        for pair in pairs:
            if not isinstance(pair, PlaylistPair):
                raise ValueError("playlist pairs must be PlaylistPair values")
            for device_id, ref in pair.refs.items():
                key = (device_id, path_key(infer_device_kind(ref.path), ref.path))
                if key in seen:
                    raise ValueError(
                        f"playlist path {ref.path!r} is used by more than one pair of device {device_id!r}"
                    )
                seen.add(key)
        object.__setattr__(self, "pairs", pairs)


def _is_within(kind: DeviceKind, raw: str, root: str) -> bool:
    return device_path(kind, raw).is_relative_to(device_path(kind, root))


def _validate_roles(value: object, device_id: str) -> tuple[RootRole, ...]:
    if not isinstance(value, tuple) or not value:
        raise ValueError(f"roles for device {device_id!r} must not be empty")
    roles = tuple(value)
    if any(not isinstance(role, RootRole) for role in roles):
        raise ValueError(f"roles for device {device_id!r} must be RootRole values")
    if len(roles) != len(set(roles)):
        raise ValueError(f"roles for device {device_id!r} must be unique")
    return roles


@dataclass(frozen=True, slots=True)
class DirectoryPair:
    """One library section mapped between devices."""

    id: str
    slot: str
    paths: Mapping[str, str]
    excluded: Mapping[str, tuple[str, ...]]
    roles: Mapping[str, tuple[RootRole, ...]]

    def __post_init__(self) -> None:
        _require_non_empty(self.id, "id")
        _require_non_empty(self.slot, "slot")
        paths = dict(self.paths)
        if not paths:
            raise ValueError("a directory pair must have at least one device path")
        for device_id, raw in paths.items():
            _require_non_empty(device_id, "path device id")
            paths[device_id] = _validate_path(raw, f"path for device {device_id!r}")
        excluded = {device_id: tuple(values) for device_id, values in self.excluded.items()}
        for device_id, values in excluded.items():
            _require_non_empty(device_id, "excluded device id")
            excluded[device_id] = tuple(
                _validate_path(raw, f"excluded path for device {device_id!r}") for raw in values
            )
        roles = {device_id: _validate_roles(values, device_id) for device_id, values in self.roles.items()}
        for device_id in roles:
            if device_id not in paths:
                raise ValueError(f"roles for device {device_id!r} require a path in the same pair")
        object.__setattr__(self, "paths", MappingProxyType(paths))
        object.__setattr__(self, "excluded", MappingProxyType(excluded))
        object.__setattr__(self, "roles", MappingProxyType(roles))

    def roles_for(self, device_id: str) -> tuple[RootRole, ...]:
        """Effective roles of this pair's root on one device."""
        return self.roles.get(device_id, (RootRole.TRACKS, RootRole.PLAYLISTS))


@dataclass(frozen=True, slots=True)
class DirectoryPairs:
    """Root value of `config/directory_pairs.yaml`."""

    schema_version: int
    targets: Mapping[str, str]
    playlist_targets: Mapping[str, str]
    pairs: tuple[DirectoryPair, ...]

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise ValueError("schema_version must be 1")
        targets = {
            device_id: _validate_path(raw, f"target for device {device_id!r}")
            for device_id, raw in self.targets.items()
        }
        playlist_targets = {
            device_id: _validate_path(raw, f"playlist target for device {device_id!r}")
            for device_id, raw in self.playlist_targets.items()
        }
        pairs = tuple(self.pairs)
        if not pairs:
            raise ValueError("directory pairs must not be empty")
        ids = [pair.id for pair in pairs]
        if len(ids) != len(set(ids)):
            raise ValueError("directory pair ids must be unique")
        roots: dict[str, list[tuple[str, str, tuple[RootRole, ...]]]] = {}
        seen: dict[str, set[str]] = {}
        for pair in pairs:
            if not isinstance(pair, DirectoryPair):
                raise ValueError("directory pairs must be DirectoryPair values")
            for device_id, raw in pair.paths.items():
                key = path_key(infer_device_kind(raw), raw)
                device_seen = seen.setdefault(device_id, set())
                if key in device_seen:
                    raise ValueError(f"equivalent paths for device {device_id!r} must not be repeated")
                device_seen.add(key)
                roots.setdefault(device_id, []).append((pair.slot, raw, pair.roles_for(device_id)))
        for pair in pairs:
            for device_id, paths in pair.excluded.items():
                device_roots = roots.get(device_id, [])
                for raw in paths:
                    kind = infer_device_kind(raw)
                    if not any(_is_within(kind, raw, root) for _, root, _roles in device_roots):
                        raise ValueError(f"excluded path {raw!r} is not inside any root of device {device_id!r}")
        _check_targets(targets, roots, RootRole.TRACKS, "target")
        _check_targets(playlist_targets, roots, RootRole.PLAYLISTS, "playlist target")
        object.__setattr__(self, "targets", MappingProxyType(targets))
        object.__setattr__(self, "playlist_targets", MappingProxyType(playlist_targets))
        object.__setattr__(self, "pairs", pairs)


def _check_targets(
    targets: Mapping[str, str],
    roots: dict[str, list[tuple[str, str, tuple[RootRole, ...]]]],
    role: RootRole,
    label: str,
) -> None:
    for device_id, target in targets.items():
        device_roots = roots.get(device_id, [])
        kind = infer_device_kind(target)
        key = path_key(kind, target)
        matching = next(((slot, raw, roles) for slot, raw, roles in device_roots if path_key(kind, raw) == key), None)
        if matching is None:
            raise ValueError(f"{label} {target!r} of device {device_id!r} must be one of its configured roots")
        if role not in matching[2]:
            raise ValueError(f"{label} {target!r} of device {device_id!r} must have the {role.value} role")


def playlist_pair_payload(pair: PlaylistPair) -> dict[str, object]:
    """The persisted JSON shape of one playlist pair."""
    return {
        "id": pair.id,
        "name": pair.name,
        "source": pair.source.value,
        "confidence": pair.confidence,
        "matched_by": pair.matched_by.value,
        "master": pair.master,
        "enabled": pair.enabled,
        "refs": {
            device_id: {
                "playlist_id": ref.playlist_id,
                "path": ref.path,
                "name": ref.name,
                "duplicates": ref.duplicates,
            }
            for device_id, ref in pair.refs.items()
        },
    }


def playlist_pair_digest(pair: PlaylistPair) -> str:
    """Canonical SHA-256 of one playlist pair as persisted configuration."""
    text = json.dumps(
        playlist_pair_payload(pair),
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


__all__ = [
    "DirectoryPair",
    "DirectoryPairs",
    "PlaylistPair",
    "PlaylistPairs",
    "PlaylistRef",
    "infer_device_kind",
    "playlist_pair_digest",
    "playlist_pair_payload",
]
