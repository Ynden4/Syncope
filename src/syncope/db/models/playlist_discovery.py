"""ORM row of stored automatic playlist discovery reports."""

from __future__ import annotations

from sqlalchemy import CheckConstraint, ForeignKey, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from syncope.db.models.base import Base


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


__all__ = ["PlaylistScanReportRow"]
