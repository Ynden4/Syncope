"""Shared fixtures for configuration unit tests."""

from typing import Any

import pytest

from unit.config.helpers import config_data


@pytest.fixture
def minimal_config() -> dict[str, Any]:
    return config_data()
