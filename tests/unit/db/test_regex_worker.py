"""Unit tests for the isolated regex worker and its executor."""

import pytest

from syncope.db.errors import RegexExecutionTimeoutError, RegexWorkerError
from syncope.db.repositories._regex import SubprocessRegexExecutor


async def test_subprocess_regex_match() -> None:
    executor = SubprocessRegexExecutor(timeout=10.0)
    try:
        assert list(await executor.match(r"^a+$", ["aaa", "b", ""])) == [True, False, False]
    finally:
        await executor.close()


async def test_empty_values_do_not_start_a_worker() -> None:
    executor = SubprocessRegexExecutor(timeout=10.0)
    try:
        assert list(await executor.match("anything", [])) == []
    finally:
        await executor.close()


async def test_timeout_kills_the_worker() -> None:
    executor = SubprocessRegexExecutor(timeout=0.01)
    try:
        with pytest.raises(RegexExecutionTimeoutError):
            await executor.match(r"(a+)+$", ["a" * 50_000 + "b"])
    finally:
        await executor.close()


async def test_invalid_pattern_is_a_worker_error() -> None:
    executor = SubprocessRegexExecutor(timeout=10.0)
    try:
        with pytest.raises(RegexWorkerError):
            await executor.match("[", ["value"])
    finally:
        await executor.close()


async def test_close_is_idempotent_and_blocks_new_matches() -> None:
    executor = SubprocessRegexExecutor(timeout=10.0)

    await executor.close()
    await executor.close()

    with pytest.raises(RegexWorkerError):
        await executor.match("a", ["a"])
