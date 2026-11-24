"""ORM rows of the durable task journal (ADR-0026).

The journal has no foreign key to the device registry: history must remain
readable after a device is renamed or removed from YAML.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, CheckConstraint, ForeignKey, Index, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from syncope.db.models.base import Base


class TaskJournalRow(Base):
    """Current state of one task; payloads are versioned JSON documents."""

    __tablename__ = "task_journal"

    task_id: Mapped[str] = mapped_column(Text, primary_key=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    device_id: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    payload_version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(nullable=True)
    updated_at: Mapped[datetime] = mapped_column(nullable=False)
    context: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    progress: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    error: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "state IN ('pending', 'running', 'succeeded', 'failed', 'cancelled', 'interrupted')",
            name="state_valid",
        ),
        CheckConstraint(
            "kind IN ('device_scan', 'catalog_scan', 'playlist_scan', 'matching', 'sync_plan', 'sync_apply')",
            name="kind_valid",
        ),
        CheckConstraint("version >= 1", name="version_positive"),
        Index("ix_task_journal_created_id", "created_at", "task_id"),
        Index("ix_task_journal_state", "state"),
        Index("ix_task_journal_device_created", "device_id", "created_at"),
    )


class TaskJournalEventRow(Base):
    """One durable event; `(task_id, sequence)` is unique and monotonic."""

    __tablename__ = "task_journal_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("task_journal.task_id", ondelete="CASCADE"),
        nullable=False,
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    timestamp: Mapped[datetime] = mapped_column(nullable=False)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)

    __table_args__ = (
        CheckConstraint("sequence >= 1", name="sequence_positive"),
        Index("ix_task_journal_events_task_sequence", "task_id", "sequence", unique=True),
    )
