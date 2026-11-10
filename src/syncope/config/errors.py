"""Configuration layer errors (ADR-0005, ADR-0025).

Every error is derived from `ConfigError`, which itself belongs to the common
`SyncopeBaseError` tree. Messages never contain secret values: validation
errors are formatted from pydantic `loc`/`msg`/`type` only.
"""

from collections.abc import Sequence

from syncope.exceptions import SyncopeBaseError


class ConfigError(SyncopeBaseError):
    """Root error of the configuration layer."""


class ConfigNotFoundError(ConfigError):
    """A required configuration file does not exist."""


class ConfigReadError(ConfigError):
    """A configuration file cannot be read or is not valid YAML."""


class ConfigValidationError(ConfigError):
    """A configuration document does not satisfy its schema or cross-file rules."""

    def __init__(self, message: str, errors: Sequence[str] = ()) -> None:
        self.errors = tuple(errors)
        detail = "; ".join(self.errors)
        super().__init__(f"{message}: {detail}" if detail else message)


class ConfigWriteError(ConfigError):
    """A configuration file cannot be written atomically."""


class ConfigConflictError(ConfigError):
    """A configuration file changed on disk after it was loaded."""


class ConfigSecretError(ConfigError):
    """A required secret is missing or malformed."""


__all__ = [
    "ConfigConflictError",
    "ConfigError",
    "ConfigNotFoundError",
    "ConfigReadError",
    "ConfigSecretError",
    "ConfigValidationError",
    "ConfigWriteError",
]
