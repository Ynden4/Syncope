"""Secrets from `.env` and the process environment (ADR-0005, ADR-0025).

Secrets never live in YAML files. Values are masked in `repr` and are never
included in error messages; only the variable name is reported when a required
secret is missing.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

from syncope.config import defaults
from syncope.config.errors import ConfigSecretError
from syncope.config.models import AppConfig


@dataclass(frozen=True, slots=True)
class Secrets:
    """Runtime secrets; future plugin tokens are added with their modules."""

    telegram_token: str | None = None

    def __repr__(self) -> str:
        token = "None" if self.telegram_token is None else "'***'"
        return f"Secrets(telegram_token={token})"

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        dotenv_path: Path | None = None,
    ) -> Secrets:
        """Read secrets from a dotenv file and the environment (environment wins)."""
        values: dict[str, str] = {}
        if dotenv_path is not None:
            values.update(_dotenv_values(dotenv_path))
        elif env is None:
            values.update(_dotenv_values(Path(".env")))
        if env is None:
            values.update(os.environ)
        else:
            values.update(env)
        token = values.get(defaults.ENV_TELEGRAM_TOKEN)
        return cls(telegram_token=token.strip() if token is not None and token.strip() else None)


def _dotenv_values(path: Path) -> dict[str, str]:
    try:
        raw = dotenv_values(path)
    except OSError:
        return {}
    return {key: value for key, value in raw.items() if value is not None}


def validate_secrets(config: AppConfig, secrets: Secrets) -> None:
    """Refuse an enabled Telegram UI without a token; never include the value."""
    if config.telegram.enabled and secrets.telegram_token is None:
        raise ConfigSecretError(f"{defaults.ENV_TELEGRAM_TOKEN} is required when telegram.enabled is true")


__all__ = ["Secrets", "validate_secrets"]
