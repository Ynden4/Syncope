"""Secret loading, masking and validation."""

from pathlib import Path

import pytest

from syncope.config.errors import ConfigSecretError
from syncope.config.models import AppConfig
from syncope.config.secrets import Secrets, validate_secrets
from unit.config.helpers import config_data, write_text


def test_dotenv_values_are_loaded(tmp_path: Path) -> None:
    dotenv = write_text(tmp_path / ".env", "SYNCOPE_TELEGRAM_TOKEN=dotenv-token\n")
    secrets = Secrets.from_env(env={}, dotenv_path=dotenv)
    assert secrets.telegram_token == "dotenv-token"


def test_environment_has_priority_over_dotenv(tmp_path: Path) -> None:
    dotenv = write_text(tmp_path / ".env", "SYNCOPE_TELEGRAM_TOKEN=dotenv-token\n")
    secrets = Secrets.from_env(env={"SYNCOPE_TELEGRAM_TOKEN": "env-token"}, dotenv_path=dotenv)
    assert secrets.telegram_token == "env-token"


def test_empty_values_are_treated_as_missing(tmp_path: Path) -> None:
    dotenv = write_text(tmp_path / ".env", "SYNCOPE_TELEGRAM_TOKEN=dotenv-token\n")
    assert Secrets.from_env(env={"SYNCOPE_TELEGRAM_TOKEN": "   "}, dotenv_path=dotenv).telegram_token is None


def test_repr_masks_the_token() -> None:
    secrets = Secrets(telegram_token="super-secret")
    assert repr(secrets) == "Secrets(telegram_token='***')"
    assert "super-secret" not in repr(secrets)
    assert repr(Secrets()) == "Secrets(telegram_token=None)"


def test_enabled_telegram_requires_a_token() -> None:
    data = config_data()
    data["telegram"] = {"enabled": True, "allowed_user_ids": [1]}
    config = AppConfig.model_validate(data)

    with pytest.raises(ConfigSecretError) as error:
        validate_secrets(config, Secrets())

    assert "SYNCOPE_TELEGRAM_TOKEN" in str(error.value)
    assert "None" not in str(error.value).replace("SYNCOPE_TELEGRAM_TOKEN", "")

    validate_secrets(config, Secrets(telegram_token="token"))


def test_disabled_telegram_does_not_require_a_token() -> None:
    validate_secrets(AppConfig.model_validate(config_data()), Secrets())
