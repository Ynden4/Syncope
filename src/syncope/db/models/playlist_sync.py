"""ORM rows of the durable playlist sync ledger."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, LargeBinary, Text
from sqlalchemy.orm import Mapped, mapped_column

from syncope.db.models.base import Base


class PlaylistSyncPlanRow(Base):
    """Sealed playlist sync artifact plus planning/apply task links."""

    __tablename__ = "playlist_sync_plans"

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


class PlaylistSyncStepRow(Base):
    """Per-write execution state of one claimed plan."""

    __tablename__ = "playlist_sync_steps"

    plan_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("playlist_sync_plans.plan_id", ondelete="CASCADE"),
        primary_key=True,
    )
    action_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    code: Mapped[str | None] = mapped_column(Text, nullable=True)
    backup: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    backup_sha256: Mapped[str | None] = mapped_column(Text, nullable=True)
    observation: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint("action_index >= 0", name="action_index_nonnegative"),
        CheckConstraint(
            "state IN ('pending', 'running', 'done', 'failed', 'uncertain')",
            name="state_valid",
        ),
        CheckConstraint(
            "observation IS NULL OR observation IN ('original', 'published', 'divergent', 'absent', 'unknown')",
            name="observation_valid",
        ),
        CheckConstraint("(backup IS NULL) = (backup_sha256 IS NULL)", name="backup_pair_valid"),
    )


class PlaylistSyncAudioGuardRow(Base):
    """Exact audio facts rechecked before a planned write is applied."""

    __tablename__ = "playlist_sync_audio_guards"

    plan_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("playlist_sync_plans.plan_id", ondelete="CASCADE"),
        primary_key=True,
    )
    action_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_id: Mapped[str] = mapped_column(Text, nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False)
    physical_key: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    modified_at: Mapped[datetime] = mapped_column(nullable=False)
    sha256: Mapped[str | None] = mapped_column(Text, nullable=True)
    track_id: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        Index("uq_playlist_sync_guard_key", "plan_id", "device_id", "physical_key", unique=True),
        CheckConstraint("action_index >= 0", name="guard_action_index_nonnegative"),
        CheckConstraint("size >= 0", name="guard_size_nonnegative"),
        CheckConstraint("sha256 IS NULL OR length(sha256) = 64", name="guard_sha256_length"),
    )


class PlaylistSyncDuplicateRow(Base):
    """One linked duplicate occurrence retained for reporting."""

    __tablename__ = "playlist_sync_duplicates"

    plan_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("playlist_sync_plans.plan_id", ondelete="CASCADE"),
        primary_key=True,
    )
    device_id: Mapped[str] = mapped_column(Text, primary_key=True)
    kept_position: Mapped[int] = mapped_column(Integer, primary_key=True)
    duplicate_position: Mapped[int] = mapped_column(Integer, primary_key=True)
    evidence: Mapped[str] = mapped_column(Text, nullable=False)
    removed: Mapped[bool] = mapped_column(nullable=False)

    __table_args__ = (
        CheckConstraint("kept_position >= 0", name="duplicate_kept_nonnegative"),
        CheckConstraint("duplicate_position > kept_position", name="duplicate_after_kept"),
        CheckConstraint("evidence IN ('same_path', 'full_sha256')", name="duplicate_evidence_valid"),
    )


class PlaylistSyncIssueRow(Base):
    """One pair-local finding of a sealed plan."""

    __tablename__ = "playlist_sync_issues"

    plan_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("playlist_sync_plans.plan_id", ondelete="CASCADE"),
        primary_key=True,
    )
    code: Mapped[str] = mapped_column(Text, primary_key=True)
    device_id: Mapped[str | None] = mapped_column(Text, primary_key=True, nullable=True)
    line: Mapped[int | None] = mapped_column(Integer, primary_key=True, nullable=True)
    blocking: Mapped[bool] = mapped_column(nullable=False)

    __table_args__ = (CheckConstraint("line IS NULL OR line >= 1", name="issue_line_positive"),)


class PlaylistScanReportRow(Base):
    """One automatic discovery proposal stored for a scan task."""

    __tablename__ = "playlist_scan_reports"

    task_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("task_journal.task_id", ondelete="CASCADE"),
        primary_key=True,
    )
    proposal_json: Mapped[str] = mapped_column(Text, primary_key=True)
    score_bps: Mapped[int] = mapped_column(Integer, nullable=False)
    matched_by: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint("score_bps >= 0 AND score_bps <= 10000", name="scan_score_range"),
        CheckConstraint("matched_by IN ('name', 'content')", name="scan_matched_by_valid"),
        CheckConstraint("status IN ('eligible', 'ambiguous', 'unverified')", name="scan_status_valid"),
    )


__all__ = [
    "PlaylistScanReportRow",
    "PlaylistSyncAudioGuardRow",
    "PlaylistSyncDuplicateRow",
    "PlaylistSyncIssueRow",
    "PlaylistSyncPlanRow",
    "PlaylistSyncStepRow",
]
