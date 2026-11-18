"""Shared fixtures for unit tests that need a real migrated SQLite schema."""

import re
from collections.abc import AsyncIterator, Sequence
from pathlib import Path

import pytest_asyncio
from sqlalchemy.engine import URL

from syncope.db.database import Database
from syncope.db.models import Base


class InProcessRegexExecutor:
    """Deterministic regex executor for repository tests; the deadline path uses a subprocess."""

    def __init__(self) -> None:
        self.closed = False

    async def match(self, pattern: str, values: Sequence[str]) -> Sequence[bool]:
        regex = re.compile(pattern)
        return [regex.search(value) is not None for value in values]

    async def close(self) -> None:
        self.closed = True


@pytest_asyncio.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    url = URL.create("sqlite+aiosqlite", database=str(tmp_path / "syncope.sqlite3"))
    instance = Database(url, regex_executor=InProcessRegexExecutor())
    async with instance.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield instance
    finally:
        await instance.close()
