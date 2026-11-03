"""Public facade for the domain layer.

`UnitOfWorkProtocol` is resolved lazily so importing any domain subpackage
does not load the whole domain (ADR-0018, ADR-0020). Domain errors are not
re-exported; import them from the concrete `syncope.domain.<package>.errors`.
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from syncope.domain.persistence import UnitOfWorkProtocol

_LAZY: dict[str, str] = {
    "UnitOfWorkProtocol": "syncope.domain.persistence",
}

__all__ = ["UnitOfWorkProtocol"]


def __getattr__(name: str) -> Any:
    module_name = _LAZY.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value
