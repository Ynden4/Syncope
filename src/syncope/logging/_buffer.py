"""Bounded priority buffer between log producers and the single worker.

Records keep global FIFO order. Per-level FIFO indexes let an overflowing
producer evict the oldest record of the least important eligible level without
scanning the whole buffer. `CRITICAL` (and higher) records are never evicted;
when the buffer consists only of such records a producer waits for the worker
to free a slot. Closing rejects new records and wakes every waiter.
"""

from __future__ import annotations

import logging
import threading
from collections import OrderedDict, deque


class PriorityBuffer:
    """Thread-safe bounded buffer with priority-aware overflow eviction."""

    __slots__ = (
        "_by_level",
        "_capacity",
        "_closed",
        "_condition",
        "_dropped",
        "_next_sequence",
        "_records",
        "_waiting",
    )

    def __init__(self, capacity: int) -> None:
        if capacity < 1:
            raise ValueError("capacity must be positive")
        self._capacity = capacity
        self._condition = threading.Condition()
        self._records: OrderedDict[int, logging.LogRecord] = OrderedDict()
        self._by_level: dict[int, deque[int]] = {}
        self._next_sequence = 0
        self._closed = False
        self._dropped: dict[int, int] = {}
        self._waiting = 0

    @property
    def capacity(self) -> int:
        """Maximum number of pending records."""
        return self._capacity

    @property
    def pending(self) -> int:
        """Number of records waiting for the worker."""
        with self._condition:
            return len(self._records)

    @property
    def closed(self) -> bool:
        """Whether new records are rejected."""
        with self._condition:
            return self._closed

    @property
    def waiting(self) -> int:
        """Number of producers waiting for space in an all-CRITICAL buffer."""
        with self._condition:
            return self._waiting

    def put(self, record: logging.LogRecord) -> bool:
        """Accept `record`, evicting a less important one if necessary."""
        level = record.levelno
        with self._condition:
            if self._closed:
                self._count_drop(level)
                return False
            if len(self._records) >= self._capacity:
                if level >= logging.CRITICAL:
                    victim = self._oldest_below_critical()
                    if victim is None:
                        while len(self._records) >= self._capacity and not self._is_closed():
                            self._waiting += 1
                            try:
                                self._condition.wait()
                            finally:
                                self._waiting -= 1
                        if self._is_closed():
                            self._count_drop(level)
                            return False
                    else:
                        self._evict(victim)
                else:
                    victim = self._oldest_at_or_below(level)
                    if victim is None:
                        self._count_drop(level)
                        return False
                    self._evict(victim)
            self._insert(record)
            self._condition.notify_all()
            return True

    def get(self) -> logging.LogRecord | None:
        """Return the oldest accepted record, or `None` once closed and drained."""
        with self._condition:
            while not self._records and not self._closed:
                self._condition.wait()
            if not self._records:
                return None
            sequence, record = self._records.popitem(last=False)
            self._remove_from_level(record.levelno, sequence)
            self._condition.notify_all()
            return record

    def close(self) -> None:
        """Reject new records and wake the worker and waiting producers."""
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    def dropped_snapshot(self) -> dict[int, int]:
        """Return a copy of loss counters keyed by record level."""
        with self._condition:
            return dict(self._dropped)

    def dropped_total(self) -> int:
        """Return the total number of rejected or evicted records."""
        with self._condition:
            return sum(self._dropped.values())

    def _insert(self, record: logging.LogRecord) -> None:
        sequence = self._next_sequence
        self._next_sequence += 1
        self._records[sequence] = record
        self._by_level.setdefault(record.levelno, deque()).append(sequence)

    def _evict(self, sequence: int) -> None:
        record = self._records.pop(sequence)
        self._remove_from_level(record.levelno, sequence)
        self._count_drop(record.levelno)

    def _remove_from_level(self, level: int, sequence: int) -> None:
        queue = self._by_level[level]
        if queue and queue[0] == sequence:
            queue.popleft()
        else:
            queue.remove(sequence)
        if not queue:
            del self._by_level[level]

    def _oldest_at_or_below(self, level: int) -> int | None:
        for candidate in sorted(self._by_level):
            if candidate >= logging.CRITICAL:
                continue
            if candidate <= level:
                return self._by_level[candidate][0]
        return None

    def _oldest_below_critical(self) -> int | None:
        for candidate in sorted(self._by_level):
            if candidate < logging.CRITICAL:
                return self._by_level[candidate][0]
        return None

    def _count_drop(self, level: int) -> None:
        self._dropped[level] = self._dropped.get(level, 0) + 1

    def _is_closed(self) -> bool:
        return self._closed


__all__ = ["PriorityBuffer"]
