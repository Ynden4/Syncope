"""Public facade for device and library paths (ADR-0007, ADR-0020).

Path models are imported eagerly. Normalization helpers are resolved lazily
because `paths.normalize` imports the device models, which are part of the
`paths ↔ devices ↔ snapshots` import cycle.

Domain errors are intentionally not re-exported; import them from
`syncope.domain.paths.errors`.
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

from syncope.domain.paths.models import CanonicalPath, DeviceLocation, RelativePath

if TYPE_CHECKING:
    from syncope.domain.paths.normalize import to_canonical, to_locations, to_target

_LAZY: dict[str, str] = {
    "to_canonical": "syncope.domain.paths.normalize",
    "to_locations": "syncope.domain.paths.normalize",
    "to_target": "syncope.domain.paths.normalize",
}

__all__ = [
    "CanonicalPath",
    "DeviceLocation",
    "RelativePath",
    "to_canonical",
    "to_locations",
    "to_target",
]


def __getattr__(name: str) -> Any:
    module_name = _LAZY.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value
