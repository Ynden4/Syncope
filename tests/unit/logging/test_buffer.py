"""Priority buffer overflow matrix and lifecycle."""

import logging
import threading

from logging_support import wait_until
from syncope.logging._buffer import PriorityBuffer

CRITICAL = logging.CRITICAL
ERROR = logging.ERROR
WARNING = logging.WARNING
INFO = logging.INFO
DEBUG = logging.DEBUG


def record(level: int, message: str) -> logging.LogRecord:
    return logging.LogRecord("syncope.test", level, __file__, 0, message, (), None)


def messages(buffer: PriorityBuffer, count: int) -> list[str]:
    result = []
    for _ in range(count):
        item = buffer.get()
        assert item is not None
        result.append(item.getMessage())
    return result


def test_info_replaces_oldest_debug_and_keeps_fifo() -> None:
    buffer = PriorityBuffer(3)
    assert buffer.put(record(DEBUG, "d1"))
    assert buffer.put(record(INFO, "i1"))
    assert buffer.put(record(INFO, "i2"))
    assert buffer.put(record(INFO, "i3"))

    assert buffer.pending == 3
    assert buffer.dropped_snapshot() == {DEBUG: 1}
    assert messages(buffer, 3) == ["i1", "i2", "i3"]


def test_info_replaces_oldest_info_when_no_lower_level_exists() -> None:
    buffer = PriorityBuffer(2)
    assert buffer.put(record(INFO, "i1"))
    assert buffer.put(record(WARNING, "w1"))
    assert buffer.put(record(INFO, "i2"))

    assert buffer.dropped_snapshot() == {INFO: 1}
    assert messages(buffer, 2) == ["w1", "i2"]


def test_debug_does_not_evict_info() -> None:
    buffer = PriorityBuffer(2)
    assert buffer.put(record(INFO, "i1"))
    assert buffer.put(record(WARNING, "w1"))
    assert not buffer.put(record(DEBUG, "d1"))

    assert buffer.dropped_snapshot() == {DEBUG: 1}
    assert buffer.pending == 2
    assert messages(buffer, 2) == ["i1", "w1"]


def test_error_can_be_lost_to_a_newer_error() -> None:
    buffer = PriorityBuffer(2)
    assert buffer.put(record(ERROR, "e1"))
    assert buffer.put(record(ERROR, "e2"))
    assert buffer.put(record(ERROR, "e3"))

    assert buffer.dropped_snapshot() == {ERROR: 1}
    assert messages(buffer, 2) == ["e2", "e3"]


def test_critical_is_never_evicted() -> None:
    buffer = PriorityBuffer(3)
    assert buffer.put(record(CRITICAL, "c1"))
    assert buffer.put(record(WARNING, "w1"))
    assert buffer.put(record(ERROR, "e1"))
    assert not buffer.put(record(INFO, "i1"))

    assert buffer.dropped_snapshot() == {INFO: 1}
    assert messages(buffer, 3) == ["c1", "w1", "e1"]


def test_critical_evicts_oldest_least_important_non_critical() -> None:
    buffer = PriorityBuffer(3)
    assert buffer.put(record(CRITICAL, "c1"))
    assert buffer.put(record(WARNING, "w1"))
    assert buffer.put(record(DEBUG, "d1"))
    assert buffer.put(record(CRITICAL, "c2"))

    assert buffer.dropped_snapshot() == {DEBUG: 1}
    assert messages(buffer, 3) == ["c1", "w1", "c2"]


def test_critical_waits_when_the_buffer_is_all_critical() -> None:
    buffer = PriorityBuffer(1)
    assert buffer.put(record(CRITICAL, "c1"))

    results: list[bool] = []
    producer = threading.Thread(target=lambda: results.append(buffer.put(record(CRITICAL, "c2"))), daemon=True)
    producer.start()
    try:
        wait_until(lambda: buffer.waiting == 1)
        assert buffer.pending == 1
        first = buffer.get()
        assert first is not None and first.getMessage() == "c1"
        producer.join(2)
        assert not producer.is_alive()
        assert results == [True]
        assert messages(buffer, 1) == ["c2"]
    finally:
        buffer.close()
        producer.join(2)


def test_close_unblocks_a_waiting_critical_producer_and_counts_the_loss() -> None:
    buffer = PriorityBuffer(1)
    assert buffer.put(record(CRITICAL, "c1"))

    results: list[bool] = []
    producer = threading.Thread(target=lambda: results.append(buffer.put(record(CRITICAL, "c2"))), daemon=True)
    producer.start()
    try:
        wait_until(lambda: buffer.waiting == 1)
        buffer.close()
        producer.join(2)
        assert not producer.is_alive()
        assert results == [False]
        assert buffer.dropped_snapshot() == {CRITICAL: 1}
        assert messages(buffer, 1) == ["c1"]
    finally:
        buffer.close()
        producer.join(2)


def test_get_returns_records_in_arrival_order_regardless_of_priority() -> None:
    buffer = PriorityBuffer(3)
    assert buffer.put(record(ERROR, "first"))
    assert buffer.put(record(DEBUG, "second"))
    assert buffer.put(record(WARNING, "third"))

    assert messages(buffer, 3) == ["first", "second", "third"]


def test_buffer_never_exceeds_capacity() -> None:
    buffer = PriorityBuffer(5)
    levels = [DEBUG, INFO, WARNING, ERROR]
    for index in range(50):
        buffer.put(record(levels[index % len(levels)], f"m{index}"))
        assert buffer.pending <= buffer.capacity
    buffer.close()
    assert buffer.get() is not None


def test_closed_buffer_rejects_records_and_get_returns_none_after_drain() -> None:
    buffer = PriorityBuffer(2)
    assert buffer.put(record(INFO, "kept"))
    buffer.close()
    assert not buffer.put(record(ERROR, "rejected"))
    assert buffer.dropped_snapshot() == {ERROR: 1}
    assert messages(buffer, 1) == ["kept"]
    assert buffer.get() is None
