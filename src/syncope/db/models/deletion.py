"""ORM rows for sealed deletion plans and their step ledger."""

from __future__ import annotations

from sqlalchemy import CheckConstraint, ForeignKey, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from syncope.db.models.base import Base


class DeletionPlanRow(Base):
    """One sealed deletion artifact; mutable state is limited to started."""

    __tablename__ = "deletion_plans"

    plan_id: Mapped[str] = mapped_column(Text, primary_key=True)
    artifact: Mapped[str] = mapped_column(Text, nullable=False)
    digest: Mapped[str] = mapped_column(Text, nullable=False)
    started: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    __table_args__ = (
        CheckConstraint("started IN (0,1)", name="started_valid"),
        CheckConstraint("length(plan_id) = 32", name="plan_id_length"),
        CheckConstraint("length(digest) = 64", name="digest_length"),
    )


class DeletionStepRow(Base):
    """Durable state of one derived deletion step."""

    __tablename__ = "deletion_steps"

    plan_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("deletion_plans.plan_id", ondelete="CASCADE"),
        primary_key=True,
    )
    step_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    code: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint("step_index >= 0", name="step_index_nonnegative"),
        CheckConstraint(
            "state IN ('pending', 'running', 'done', 'failed', 'uncertain')",
            name="state_valid",
        ),
    )


__all__ = ["DeletionPlanRow", "DeletionStepRow"]
