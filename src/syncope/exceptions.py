"""Layer bases of the Syncope exception hierarchy.

`SyncopeBaseError` is the root of the tree: everything raised by the project
inherits from it, so callers (UI, logs) may catch the whole hierarchy at once.
Only these layer bases live here; concrete errors live in exactly one
`errors.py` module next to the code that raises them (e.g.
`syncope/domain/tracks/errors.py`).
"""


class SyncopeBaseError(Exception):
    """Base error for all Syncope exceptions."""


class DomainError(SyncopeBaseError):
    """Base error for the domain layer."""


class ApplicationError(SyncopeBaseError):
    """Base error for the application layer."""


class InfrastructureError(SyncopeBaseError):
    """Base error for the infrastructure layer."""


class DatabaseError(SyncopeBaseError):
    """Base error for the persistence layer."""


class ConfigError(SyncopeBaseError):
    """Base error for the configuration layer."""


class LoggingError(SyncopeBaseError):
    """Base error for the logging runtime."""


__all__ = [
    "ApplicationError",
    "ConfigError",
    "DatabaseError",
    "DomainError",
    "InfrastructureError",
    "LoggingError",
    "SyncopeBaseError",
]
