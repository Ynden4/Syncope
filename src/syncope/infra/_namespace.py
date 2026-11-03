"""Reserved service-object namespace shared by filesystem transports.

Only the exact internal patterns are hidden from user-visible observations;
arbitrary ``.syncope-*`` names remain ordinary user data. Skipping a reserved
object is an explicit system coverage boundary, not a user exclusion rule.
"""

from __future__ import annotations

import re
from pathlib import PurePath

_UPLOAD_DIRECTORY = re.compile(r"\.syncope-[0-9a-f]{32}")
_PROBE_DIRECTORY = re.compile(r"\.syncope-probe-[0-9a-f]{32}")
_WINDOWS_TEMP_FILE = re.compile(r"\.syncope-[0-9a-f]{32}\.tmp")


def is_reserved_service_name(name: str) -> bool:
    """Whether one path component is an exact service-object name."""
    return bool(
        _UPLOAD_DIRECTORY.fullmatch(name) or _PROBE_DIRECTORY.fullmatch(name) or _WINDOWS_TEMP_FILE.fullmatch(name)
    )


def contains_reserved_component(path: PurePath) -> bool:
    """Whether any component of a path is reserved for service objects."""
    return any(is_reserved_service_name(part) for part in path.parts)
