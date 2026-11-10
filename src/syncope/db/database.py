"""Async SQLite engine, session factory and UnitOfWork entry point (ADR-0004)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from syncope.db.errors import DatabaseConfigurationError
from syncope.db.repositories._regex import SubprocessRegexExecutor
from syncope.db.repositories.protocols import LocationResolverProtocol, RegexExecutorProtocol
from syncope.db.unit_of_work import SqlUnitOfWork

DEFAULT_DATABASE_URL = "sqlite+aiosqlite:///data/syncope.sqlite3"


def _as_url(url: str | URL) -> URL:
    try:
        return url if isinstance(url, URL) else make_url(url)
    except Exception as exc:
        raise DatabaseConfigurationError(f"invalid database URL: {url!r}") from exc


def ensure_database_directory(url: str | URL) -> None:
    """Create the parent directory of a file-backed SQLite database before connecting."""
    parsed = _as_url(url)
    if not parsed.drivername.startswith("sqlite"):
        return
    database = parsed.database
    if not database or database == ":memory:" or database.startswith("file:"):
        return
    Path(database).expanduser().parent.mkdir(parents=True, exist_ok=True)


def _set_sqlite_pragmas(dbapi_connection: Any, _: Any) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
    finally:
        cursor.close()


class Database:
    """Owns the engine, session factory and the shared bounded regex executor."""

    def __init__(
        self,
        url: str | URL = DEFAULT_DATABASE_URL,
        *,
        location_resolver: LocationResolverProtocol | None = None,
        regex_timeout: float = 2.0,
        regex_executor: RegexExecutorProtocol | None = None,
        busy_timeout: float = 30.0,
        echo: bool = False,
    ) -> None:
        if regex_timeout <= 0:
            raise DatabaseConfigurationError("regex timeout must be positive")
        if busy_timeout <= 0:
            raise DatabaseConfigurationError("busy timeout must be positive")
        parsed = _as_url(url)
        try:
            ensure_database_directory(parsed)
        except Exception as exc:
            raise DatabaseConfigurationError(f"cannot create the database directory: {exc}") from exc
        self._url = parsed
        self._is_sqlite = parsed.drivername.startswith("sqlite")
        try:
            self._engine = create_async_engine(
                parsed,
                echo=echo,
                connect_args={"timeout": busy_timeout} if self._is_sqlite else {},
            )
        except Exception as exc:
            raise DatabaseConfigurationError(f"cannot create the database engine: {exc}") from exc
        if self._is_sqlite:
            event.listens_for(self._engine.sync_engine, "connect")(_set_sqlite_pragmas)
        self._session_factory = async_sessionmaker(self._engine, expire_on_commit=False, autoflush=False)
        self._location_resolver = location_resolver
        self._regex_executor = (
            regex_executor if regex_executor is not None else SubprocessRegexExecutor(timeout=regex_timeout)
        )
        self._closed = False

    @property
    def engine(self) -> AsyncEngine:
        """Engine access for migrations and test schema setup."""
        return self._engine

    @property
    def url(self) -> URL:
        return self._url

    def unit_of_work(self) -> SqlUnitOfWork:
        """Open one transaction; repositories share its session and never commit."""
        return SqlUnitOfWork(
            self._session_factory,
            location_resolver=self._location_resolver,
            regex_executor=self._regex_executor,
        )

    async def close(self) -> None:
        """Terminate active regex workers and dispose the engine; safe to call repeatedly."""
        if self._closed:
            return
        self._closed = True
        try:
            await self._regex_executor.close()
        finally:
            await self._engine.dispose()
