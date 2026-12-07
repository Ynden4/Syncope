"""Application-owned scalar configuration contracts.

These names used to live in the YAML schema modules. They are pure values, so
application services depend on them directly while `syncope.config` re-exports
them for its public compatibility surface.
"""

from enum import StrEnum
from typing import Final, Literal


class ScopePolicy(StrEnum):
    """Reach of a full-sync deletion decision across known catalog locations."""

    DEVICE = "device"
    CATALOG_SCOPE = "catalog_scope"


class MissingEntriesMode(StrEnum):
    """Policy for playlist lines whose file exists on neither paired device."""

    OFF = "off"
    REPORT = "report"
    REMOVE = "remove"


class MissingPlaylistsMode(StrEnum):
    """Policy for a master playlist file that no longer exists."""

    KEEP = "keep"
    REPORT = "report"
    DELETE = "delete"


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


type DuplicateMode = Literal["off", "report", "remove"]

MASTER_BIDIRECTIONAL: Final = "bidirectional"

__all__ = [
    "MASTER_BIDIRECTIONAL",
    "DuplicateMode",
    "MissingEntriesMode",
    "MissingPlaylistsMode",
    "PlaylistMatchKind",
    "PlaylistPairSource",
    "ScopePolicy",
]
