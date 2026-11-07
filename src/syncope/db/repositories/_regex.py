"""Bounded regex evaluation in an isolated subprocess (ADR-0020)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy import Column, Integer, MetaData, Table, delete, insert, text
from sqlalchemy.ext.asyncio import AsyncSession

from syncope.db.errors import RegexExecutionTimeoutError, RegexWorkerError

REGEX_IDS_TABLE = Table("_syncope_regex_ids", MetaData(), Column("id", Integer, primary_key=True))
_INSERT_CHUNK = 500


class SubprocessRegexExecutor:
    """Run `re.search` in a short-lived worker process with a shared deadline."""

    def __init__(self, *, timeout: float = 2.0, worker_path: Path | None = None) -> None:
        if timeout <= 0:
            raise ValueError("regex timeout must be positive")
        self._timeout = timeout
        self._worker_path = worker_path or Path(__file__).with_name("_regex_worker.py")
        self._processes: set[asyncio.subprocess.Process] = set()
        self._closed = False

    async def match(self, pattern: str, values: Sequence[str]) -> Sequence[bool]:
        if self._closed:
            raise RegexWorkerError("regex executor is closed")
        if not values:
            return []
        payload = json.dumps({"pattern": pattern, "values": list(values)}, ensure_ascii=False).encode("utf-8")
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                str(self._worker_path),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise RegexWorkerError(f"cannot start the regex worker: {exc}") from exc
        self._processes.add(process)
        try:
            try:
                stdout, stderr = await asyncio.wait_for(process.communicate(payload), timeout=self._timeout)
            except TimeoutError:
                await self._terminate(process)
                raise RegexExecutionTimeoutError(
                    f"regex evaluation exceeded the {self._timeout:.2f}s deadline"
                ) from None
        finally:
            self._processes.discard(process)
        if process.returncode != 0:
            message = stderr.decode("utf-8", errors="replace").strip()
            raise RegexWorkerError(f"regex worker failed with exit code {process.returncode}: {message}")
        try:
            matched = json.loads(stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RegexWorkerError("regex worker returned invalid JSON") from exc
        if (
            not isinstance(matched, list)
            or len(matched) != len(values)
            or any(not isinstance(item, bool) for item in matched)
        ):
            raise RegexWorkerError("regex worker returned an unexpected payload")
        return matched

    async def close(self) -> None:
        self._closed = True
        for process in tuple(self._processes):
            await self._terminate(process)
        self._processes.clear()

    @staticmethod
    async def _terminate(process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        with contextlib.suppress(ProcessLookupError):
            await process.wait()


async def ensure_regex_temp_table(session: AsyncSession) -> None:
    await session.execute(text("CREATE TEMP TABLE IF NOT EXISTS _syncope_regex_ids (id INTEGER PRIMARY KEY)"))


async def replace_regex_ids(session: AsyncSession, ids: Sequence[int]) -> None:
    """Replace the per-query matched surrogate ids in the connection-local temp table."""
    await ensure_regex_temp_table(session)
    await session.execute(delete(REGEX_IDS_TABLE))
    for start in range(0, len(ids), _INSERT_CHUNK):
        chunk = ids[start : start + _INSERT_CHUNK]
        if chunk:
            await session.execute(insert(REGEX_IDS_TABLE), [{"id": item} for item in chunk])
