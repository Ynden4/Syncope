"""ORM rows of the durable full-sync run ledger (ADR-0033)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from syncope.db.models.base import Base


class FullSyncRunRow(Base):
    """One full-sync task with references to its sealed subplans."""

    __tablename__ = "full_sync_runs"

    task_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("task_journal.task_id", ondelete="CASCADE"),
        primary_key=True,
    )
    catalog_plan_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("sync_plans.plan_id", ondelete="RESTRICT"),
        nullable=False,
    )
    playlist_plan_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("playlist_sync_plans.plan_id", ondelete="RESTRICT"),
        nullable=False,
    )
    deletion_plan_json: Mapped[str] = mapped_column(Text, nullable=False)
    deletion_plan_digest: Mapped[str] = mapped_column(Text, nullable=False)
    payload_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    phase: Mapped[str] = mapped_column(Text, nullable=False, default="catalog_copy", server_default="catalog_copy")
    warnings_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]", server_default="[]")
    complete: Mapped[bool] = mapped_column(nullable=False, default=False, server_default="0")
    requires_new_plan: Mapped[bool] = mapped_column(nullable=False, default=False, server_default="0")
    state: Mapped[str] = mapped_column(Text, nullable=False, default="planned", server_default="planned")
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False)
    updated_at: Mapped[datetime] = mapped_column(nullable=False)

    __table_args__ = (
        CheckConstraint("length(deletion_plan_digest) = 64", name="deletion_digest_length"),
        CheckConstraint("payload_version = 1", name="payload_version_valid"),
        CheckConstraint(
            "state IN ('planned', 'running', 'succeeded', 'failed', 'cancelled', 'interrupted')",
            name="state_valid",
        ),
        CheckConstraint(
            "phase IN ('catalog_copy', 'playlist_write', 'omni_delete', 'database_cleanup', 'complete')",
            name="phase_valid",
        ),
        CheckConstraint("complete IN (0, 1)", name="complete_boolean"),
        CheckConstraint("requires_new_plan IN (0, 1)", name="requires_new_plan_boolean"),
        Index("ix_full_sync_runs_state", "state"),
    )


class FullSyncActionRow(Base):
    """Durable state of one catalog, playlist, deletion or database action."""

    __tablename__ = "full_sync_actions"

    task_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("full_sync_runs.task_id", ondelete="CASCADE"),
        primary_key=True,
    )
    action_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    phase: Mapped[str] = mapped_column(Text, primary_key=True, nullable=False)
    kind: Mapped[str] = mapped_column(Text, primary_key=True, nullable=False)
    subplan_index: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False, default="pending", server_default="pending")
    code: Mapped[str | None] = mapped_column(Text, nullable=True)
    observation: Mapped[str | None] = mapped_column(Text, nullable=True)
    device_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    path: Mapped[str | None] = mapped_column(Text, nullable=True)
    target_track_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(nullable=False)

    __table_args__ = (
        CheckConstraint("action_index >= 0", name="action_index_nonnegative"),
        CheckConstraint("subplan_index >= 0", name="subplan_index_nonnegative"),
        CheckConstraint(
            "phase IN ('catalog_copy', 'playlist_write', 'omni_delete', 'database_cleanup')",
            name="phase_valid",
        ),
        CheckConstraint(
            "kind IN ('catalog_copy', 'playlist_write', 'audio_unlink', 'playlist_purge', "
            "'playlist_delete', 'catalog_ingest', 'catalog_delete', 'database_commit')",
            name="kind_valid",
        ),
        CheckConstraint(
            "state IN ('pending', 'running', 'done', 'failed', 'uncertain')",
            name="state_valid",
        ),
        Index("ix_full_sync_actions_task_state", "task_id", "state"),
        Index("uq_full_sync_action_subplan", "task_id", "kind", "subplan_index", unique=True),
    )


__all__ = ["FullSyncActionRow", "FullSyncRunRow"]
