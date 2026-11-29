"""Schemas for the standalone pair files (ADR-0025).

`directory_pairs.yaml` is a hand-maintained map of library roots between
Windows and Android devices. `playlist_pairs.yaml` is auto-populated by
`application/playlists` through `PlaylistPairStore.merge_auto()`; manual edits
are marked `source: manual` and survive auto-merges.

Both files are keyed by device id, so the number of devices is not limited by
the schema. Platform-specific path rules are applied lexically; the config
layer later validates device ids and path platforms against `devices.items`.
"""

from enum import StrEnum
from pathlib import PureWindowsPath
from typing import Annotated, Self

from pydantic import ConfigDict, Field, RootModel, field_validator, model_validator

from syncope.config.defaults import MASTER_BIDIRECTIONAL
from syncope.config.models import (
    ConfigModel,
    NonEmptyStr,
    PlaylistDuplicateMode,
    SchemaVersion,
    StrictBool,
    StrictFloat,
)
from syncope.domain.devices.models import DeviceKind, RootRole, device_path, path_key
from syncope.exceptions import DomainError


def infer_device_kind(raw: str) -> DeviceKind:
    """Infer the platform from a path spelling (Windows drive/UNC vs POSIX)."""
    return DeviceKind.WINDOWS if PureWindowsPath(raw).drive else DeviceKind.ANDROID


def _validate_device_path(kind: DeviceKind, raw: str) -> None:
    try:
        device_path(kind, raw)
    except DomainError as exc:
        raise ValueError(str(exc)) from exc


def validate_any_device_path(raw: str) -> DeviceKind:
    """Validate an absolute path against the platform inferred from its spelling."""
    kind = infer_device_kind(raw)
    _validate_device_path(kind, raw)
    return kind


def _is_within(kind: DeviceKind, raw: str, root: str) -> bool:
    return device_path(kind, raw).is_relative_to(device_path(kind, root))


class DirectoryTargetsConfig(RootModel[dict[NonEmptyStr, NonEmptyStr]]):
    """Main folder per device id; a disabled device may omit its target."""

    model_config = ConfigDict(frozen=True, validate_default=True)

    @model_validator(mode="after")
    def _check_targets(self) -> Self:
        for raw in self.root.values():
            validate_any_device_path(raw)
        return self


class DirectoryPairExcludedConfig(RootModel[dict[NonEmptyStr, tuple[NonEmptyStr, ...]]]):
    """Excluded folders per device id."""

    model_config = ConfigDict(frozen=True, validate_default=True)

    @model_validator(mode="after")
    def _check_excluded(self) -> Self:
        for paths in self.root.values():
            for raw in paths:
                validate_any_device_path(raw)
        return self


class DirectoryPairConfig(ConfigModel):
    """One library section mapped between devices."""

    id: NonEmptyStr
    slot: NonEmptyStr
    paths: dict[NonEmptyStr, NonEmptyStr] = Field(min_length=1)
    excluded: DirectoryPairExcludedConfig = Field(default_factory=lambda: DirectoryPairExcludedConfig({}))
    roles: dict[NonEmptyStr, tuple[RootRole, ...]] = Field(default_factory=dict)

    @field_validator("paths")
    @classmethod
    def _check_paths(cls, value: dict[str, str]) -> dict[str, str]:
        for raw in value.values():
            validate_any_device_path(raw)
        return value

    @model_validator(mode="after")
    def _at_least_one_side(self) -> Self:
        if not self.paths:
            raise ValueError("a directory pair must have at least one device path")
        for device_id, roles in self.roles.items():
            if device_id not in self.paths:
                raise ValueError(f"roles for device {device_id!r} require a path in the same pair")
            if not roles:
                raise ValueError(f"roles for device {device_id!r} must not be empty")
            if len(roles) != len(set(roles)):
                raise ValueError(f"roles for device {device_id!r} must be unique")
        return self

    def roles_for(self, device_id: str) -> tuple[RootRole, ...]:
        """Effective roles of this pair's root on one device."""
        return self.roles.get(device_id, (RootRole.TRACKS, RootRole.PLAYLISTS))


class DirectoryPairsConfig(ConfigModel):
    """Root schema of `config/directory_pairs.yaml`."""

    schema_version: SchemaVersion
    targets: DirectoryTargetsConfig = Field(default_factory=lambda: DirectoryTargetsConfig({}))
    playlist_targets: DirectoryTargetsConfig = Field(default_factory=lambda: DirectoryTargetsConfig({}))
    pairs: tuple[DirectoryPairConfig, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_pairs(self) -> Self:
        ids = [pair.id for pair in self.pairs]
        if len(ids) != len(set(ids)):
            raise ValueError("directory pair ids must be unique")

        roots: dict[str, list[tuple[str, str, tuple[RootRole, ...]]]] = {}
        seen: dict[str, set[str]] = {}
        for pair in self.pairs:
            for device_id, raw in pair.paths.items():
                kind = infer_device_kind(raw)
                key = path_key(kind, raw)
                device_seen = seen.setdefault(device_id, set())
                if key in device_seen:
                    raise ValueError(f"equivalent paths for device {device_id!r} must not be repeated")
                device_seen.add(key)
                roots.setdefault(device_id, []).append((pair.slot, raw, pair.roles_for(device_id)))

        for pair in self.pairs:
            for device_id, paths in pair.excluded.root.items():
                device_roots = roots.get(device_id, [])
                for raw in paths:
                    kind = infer_device_kind(raw)
                    if not any(_is_within(kind, raw, root) for _, root, _roles in device_roots):
                        raise ValueError(f"excluded path {raw!r} is not inside any root of device {device_id!r}")

        for device_id, target in self.targets.root.items():
            self._check_target(device_id, target, roots, RootRole.TRACKS, "target")
        for device_id, target in self.playlist_targets.root.items():
            self._check_target(device_id, target, roots, RootRole.PLAYLISTS, "playlist target")
        return self

    def _check_target(
        self,
        device_id: str,
        target: str,
        roots: dict[str, list[tuple[str, str, tuple[RootRole, ...]]]],
        role: RootRole,
        label: str,
    ) -> None:
        device_roots = roots.get(device_id, [])
        kind = infer_device_kind(target)
        key = path_key(kind, target)
        matching = next(((slot, raw, roles) for slot, raw, roles in device_roots if path_key(kind, raw) == key), None)
        if matching is None:
            raise ValueError(f"{label} {target!r} of device {device_id!r} must be one of its configured roots")
        if role not in matching[2]:
            raise ValueError(f"{label} {target!r} of device {device_id!r} must have the {role.value} role")
        target_path = device_path(kind, target)
        for pair in self.pairs:
            for raw in pair.excluded.root.get(device_id, ()):
                if target_path.is_relative_to(device_path(kind, raw)):
                    raise ValueError(f"{label} of device {device_id!r} must not be covered by an excluded folder")


class PlaylistPairSource(StrEnum):
    """Who owns a playlist pair record."""

    AUTO = "auto"
    MANUAL = "manual"


class PlaylistMatchKind(StrEnum):
    """How a playlist pair was established."""

    NAME = "name"
    CONTENT = "content"
    MANUAL = "manual"
    CREATED = "created"


class PlaylistRefConfig(ConfigModel):
    """Reference to one playlist copy on a device."""

    playlist_id: NonEmptyStr | None = None
    path: NonEmptyStr
    name: NonEmptyStr
    duplicates: PlaylistDuplicateMode | None = None

    @field_validator("path")
    @classmethod
    def _check_path(cls, value: str) -> str:
        validate_any_device_path(value)
        return value


class PlaylistPairConfig(ConfigModel):
    """One playlist pair with an optional master device."""

    id: NonEmptyStr
    name: NonEmptyStr
    source: PlaylistPairSource
    confidence: Annotated[StrictFloat, Field(ge=0, le=1)] | None = None
    matched_by: PlaylistMatchKind
    master: NonEmptyStr | None = None
    enabled: StrictBool = True
    refs: dict[NonEmptyStr, PlaylistRefConfig] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_pair(self) -> Self:
        if not self.refs:
            raise ValueError("a playlist pair must have at least one device reference")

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

        if self.master is not None and self.master != MASTER_BIDIRECTIONAL and self.master not in self.refs:
            raise ValueError(f"master {self.master!r} must be one of the pair's device references")
        return self


class PlaylistPairsConfig(ConfigModel):
    """Root schema of `config/playlist_pairs.yaml`; the list may be empty."""

    schema_version: SchemaVersion
    pairs: tuple[PlaylistPairConfig, ...] = ()

    @model_validator(mode="after")
    def _check_pairs(self) -> Self:
        ids = [pair.id for pair in self.pairs]
        if len(ids) != len(set(ids)):
            raise ValueError("playlist pair ids must be unique")

        seen: set[tuple[str, str]] = set()
        for pair in self.pairs:
            for device_id, ref in pair.refs.items():
                kind = infer_device_kind(ref.path)
                key = (device_id, path_key(kind, ref.path))
                if key in seen:
                    raise ValueError(
                        f"playlist path {ref.path!r} is used by more than one pair of device {device_id!r}"
                    )
                seen.add(key)
        return self


__all__ = [
    "DirectoryPairConfig",
    "DirectoryPairExcludedConfig",
    "DirectoryPairsConfig",
    "DirectoryTargetsConfig",
    "PlaylistMatchKind",
    "PlaylistPairConfig",
    "PlaylistPairSource",
    "PlaylistPairsConfig",
    "PlaylistRefConfig",
    "infer_device_kind",
    "validate_any_device_path",
]
