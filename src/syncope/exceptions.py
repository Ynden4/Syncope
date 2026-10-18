"""Exception hierarchy for Syncope.

`SyncopeBaseError` is the root of the tree: everything raised by the project
inherits from it, so callers (UI, logs) may catch the whole hierarchy at once.
Layer-specific bases live here as well; concrete errors live next to the code
that raises them (e.g. `syncope/domain/tracks/errors.py`).
"""


class SyncopeBaseError(Exception):
    """Base error for all Syncope exceptions."""


class DomainError(SyncopeBaseError):
    """Base error for the domain layer."""
