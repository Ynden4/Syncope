"""Fixtures for logging unit tests."""

import pytest


@pytest.fixture(autouse=True)
async def _isolate_logging(isolate_logging):
    yield
