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
            "kind IN ('device_scan', 'catalog_scan', 'playlist_scan', 'matching', "
            "'catalog_sync_plan', 'catalog_sync_apply', "
            "'playlist_discover', 'playlist_sync_plan', 'playlist_sync_apply', 'full_sync')",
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


class SyncPlanRow(Base):
    """Sealed dry plan artifact plus its planning/apply task links."""

    __tablename__ = "sync_plans"

    plan_id: Mapped[str] = mapped_column(Text, primary_key=True)
    plan_task_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("task_journal.task_id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    artifact: Mapped[str] = mapped_column(Text, nullable=False)
    artifact_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    apply_task_id: Mapped[str | None] = mapped_column(
        Text,
        ForeignKey("task_journal.task_id", ondelete="RESTRICT"),
        nullable=True,
        unique=True,
    )

    __table_args__ = (CheckConstraint("length(artifact_sha256) = 64", name="artifact_sha256_length"),)


class SyncStepRow(Base):
    """Per-action execution state of one claimed plan."""

    __tablename__ = "sync_steps"

    plan_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("sync_plans.plan_id", ondelete="CASCADE"),
        primary_key=True,
    )
    action_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    code: Mapped[str | None] = mapped_column(Text, nullable=True)
    observation: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint("action_index >= 0", name="action_index_nonnegative"),
        CheckConstraint(
            "state IN ('pending', 'running', 'done', 'failed', 'uncertain')",
            name="state_valid",
        ),
        CheckConstraint(
            "observation IS NULL OR observation IN ('absent_now', 'matches_expected', 'divergent', 'unknown')",
            name="observation_valid",
        ),
    )
