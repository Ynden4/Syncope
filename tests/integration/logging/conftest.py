"""Fixtures for logging integration tests."""

import pytest


@pytest.fixture(autouse=True)
async def _isolate_logging(isolate_logging):
    yield
